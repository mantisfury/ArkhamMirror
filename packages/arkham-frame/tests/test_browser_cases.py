"""Browser selection is a per-request view, independently of the API default."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import Depends, FastAPI, Request

from arkham_frame.api.projects import router
from arkham_frame.frame import ArkhamFrame
from arkham_frame.middleware.tenant import (
    TenantContextMiddleware, browser_project, get_current_tenant_id, set_current_tenant_id,
)
from arkham_frame.services.database import DatabaseService
from arkham_frame.services.documents import DocumentError, DocumentService
from arkham_frame.services.projects import ProjectService


@pytest.mark.asyncio
async def test_concurrent_browser_cases_and_stale_intake(release_db_url, monkeypatch):
    from arkham_shard_ingest import api as ingest
    from arkham_shard_search.engines.keyword import KeywordSearchEngine
    from arkham_shard_search.models import SearchQuery

    db = DatabaseService(SimpleNamespace(
        database_url=release_db_url.set(drivername="postgresql").render_as_string(hide_password=False)
    ))
    before = get_current_tenant_id()
    tenant, account = uuid4(), uuid4()
    await db.initialize()
    try:
        monkeypatch.setattr("arkham_frame.frame._frame_instance", None)
        frame = ArkhamFrame()
        monkeypatch.setattr("arkham_frame.main.get_frame", lambda: frame)
        frame.documents = DocumentService(db)
        frame.projects = ProjectService(db)
        await frame.documents.initialize()
        await frame.projects.initialize()

        async def identity(request: Request):
            set_current_tenant_id(tenant)
            request.state.user = SimpleNamespace(id=account, tenant_id=tenant)

        app = FastAPI(dependencies=[Depends(identity)])
        app.add_middleware(TenantContextMiddleware)
        app.include_router(router, prefix="/api/projects")
        app.include_router(ingest.router)
        intake = SimpleNamespace(
            upload_destination=lambda: frame.active_project_id or "global",
            receive_file=AsyncMock(), receive_batch=AsyncMock(), max_file_size=4096,
        )
        monkeypatch.setattr(ingest, "_intake_manager", intake)
        engine = KeywordSearchEngine(db, frame=frame)

        @app.get("/hits")
        async def hits():
            await asyncio.sleep(.01)  # overlap the two request contexts
            return [hit.title for hit in await engine.search(SearchQuery("receipt"))]

        set_current_tenant_id(uuid4())
        foreign = await frame.projects.create_project("Other organization")
        set_current_tenant_id(tenant)
        a, b = [await frame.projects.create_project(name) for name in ("A", "B")]
        for project in (a, b):
            doc = await frame.documents.create_document(project.name + ".txt", b"receipt", project_id=project.id)
            await frame.documents.add_chunk(doc.id, 0, "receipt", 0, 7)
        assert await frame.set_active_project(a.id)

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
            def scope(case):
                return {"X-Arkham-Project": case}

            active = "/api/projects/active"
            response = await api.put(active, headers=scope(a.id), json={"project_id": b.id})
            assert response.json()["project_id"] == b.id
            assert (await api.get(active)).json()["project_id"] == a.id
            assert not (await api.get(active, headers=scope("global"))).json()["active"]
            assert (await api.get(active, headers=scope(foreign.id))).status_code == 409
            responses = await asyncio.gather(*(api.get("/hits", headers=scope(p.id)) for p in (a, b)))
            assert [r.json() for r in responses] == [["A.txt"], ["B.txt"]]
            assert browser_project.get() is None

            # An outdated choice must fail before a file is received.
            for route, field in [("upload", "file"), ("upload/batch", "files")]:
                for headers in [scope(a.id), {"Sec-Fetch-Site": "same-origin"},
                                {**scope(a.id), "X-Arkham-Destination": b.id},
                                {**scope(foreign.id), "X-Arkham-Destination": foreign.id}]:
                    result = await api.post("/api/ingest/" + route, headers=headers,
                                            files={field: ("a.txt", b"sample")})
                    assert result.status_code == 409, result.text
            await frame.projects.update_project(b.id, settings={"status": "archived"})
            result = await api.post("/api/ingest/upload", headers={
                **scope(b.id), "X-Arkham-Destination": b.id,
            }, files={"file": ("a.txt", b"sample")})
            assert result.status_code == 409
            with pytest.raises(DocumentError):
                await frame.documents.create_document("late.txt", b"receipt", project_id=b.id)
            # The selector can recover without clearing any other selection.
            response = await api.put(active, headers=scope(b.id), json={"project_id": None})
            assert response.is_success and response.json()["project_id"] is None
            assert (await api.get(active)).json()["project_id"] == a.id
            intake.receive_file.assert_not_called()
            intake.receive_batch.assert_not_called()
    finally:
        set_current_tenant_id(before)
        await db.shutdown()


@pytest.mark.asyncio
async def test_batch_snapshots_destination_once():
    from arkham_shard_ingest.intake import IntakeManager
    from arkham_shard_ingest.models import JobStatus
    from unittest.mock import Mock

    manager = SimpleNamespace(
        _batches={}, _shard=None, upload_destination=Mock(side_effect=["a", "b"]),
        receive_file=AsyncMock(return_value=SimpleNamespace(status=JobStatus.PENDING)),
    )
    batch = await IntakeManager.receive_batch(manager, [(None, "first"), (None, "second")])
    assert len(batch.jobs) == 2
    manager.upload_destination.assert_called_once()
    assert [call.kwargs["destination"] for call in manager.receive_file.await_args_list] == ["a", "a"]
