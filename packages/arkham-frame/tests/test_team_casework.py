"""Team casework through HTTP and isolated PostgreSQL, with real project checks."""
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from sqlalchemy.orm import Session

from arkham_frame.api import team_casework
from arkham_frame.auth import dependencies, team_schema
from arkham_frame.auth.models import Base, Installation, Tenant, User
from arkham_frame.middleware.tenant import get_current_tenant_id, set_current_tenant_id
from arkham_frame.services.database import DatabaseService
from arkham_frame.services.documents import DocumentService
from arkham_frame.services.projects import ProjectService
from arkham_frame.services.storage import StorageService
from arkham_shard_ingest import IngestShard
from arkham_shard_ingest.intake import IntakeManager, JobDispatcher
from arkham_shard_parse import ParseShard


@pytest_asyncio.fixture
async def workspace(release_db_url, worker_database_url, tmp_path, monkeypatch):
    db = DatabaseService(SimpleNamespace(database_url=worker_database_url))
    await db.initialize()
    auth = create_async_engine(release_db_url)
    sessions = async_sessionmaker(auth)
    previous = get_current_tenant_id()
    tenant = uuid4()
    set_current_tenant_id(tenant)
    try:
        projects = ProjectService(db=db)
        storage = StorageService({"storage.base_path": str(tmp_path)}, db=db)
        await storage.initialize()
        documents = DocumentService(db=db, storage=storage)
        await documents.initialize()
        await projects.initialize()
        events = SimpleNamespace(emit=AsyncMock())
        services = {"database": db, "documents": documents, "events": events}
        parser, ingest = ParseShard(), IngestShard()
        frame = SimpleNamespace(
            get_service=services.get, shards={"parse": parser, "ingest": ingest}, active_project_id="elsewhere",
        )
        monkeypatch.setattr(team_casework, "_frame", lambda: frame)
        parser._frame = frame
        ingest._db = db
        ingest._frame = frame
        await ingest._create_schema()
        intake = IntakeManager(tmp_path / "documents", shard=ingest)
        ingest.intake_manager = intake
        workers = SimpleNamespace(enqueue=AsyncMock())
        ingest.job_dispatcher = JobDispatcher(workers, intake)
        with db._engine.begin() as conn:
            conn.execute(text("CREATE SCHEMA IF NOT EXISTS arkham_auth"))
            Base.metadata.create_all(conn)
            team_schema.create_schema(conn)
            team_casework.create_schema(conn)
        analyst = User(id=uuid4(), tenant_id=tenant, role="analyst", display_name="Reader",
                       email="analyst@example.org", hashed_password="unused")
        viewer = User(id=uuid4(), tenant_id=tenant, role="viewer", email="viewer@example.org",
                      hashed_password="unused")
        other = User(id=uuid4(), tenant_id=tenant, role="analyst", email="other@example.org",
                     hashed_password="unused")
        with Session(db._engine, expire_on_commit=False) as session:
            session.add(Tenant(id=tenant, name="Org", slug="org"))
            session.flush()
            session.add_all([analyst, viewer, other])
            session.add(Installation(id=1, claimed=True, team_enabled=True, legacy_tenant_id=tenant))
            session.commit()
        with db._engine.begin() as conn:
            params = {"tenant": tenant, "a": analyst.id, "v": viewer.id, "o": other.id}
            conn.execute(text("""
                INSERT INTO arkham_frame.projects (id, tenant_id, name)
                VALUES ('assigned', :tenant, 'Assigned'), ('elsewhere', :tenant, 'Elsewhere')
            """), params)
            conn.execute(text("""
                INSERT INTO arkham_auth.team_assignments VALUES (:a,'assigned'), (:o,'assigned')
            """), params)
            conn.execute(text("INSERT INTO arkham_auth.team_supervisors VALUES (:v, :a)"), params)
            conn.execute(text("INSERT INTO arkham_auth.team_delegations VALUES (:a, :v, 'assigned')"), params)

        state = SimpleNamespace(user=analyst, analyst=analyst, viewer=viewer, other=other,
                                db=db, intake=intake, workers=workers, ingest=ingest, events=events,
                                documents=documents, storage=storage)

        async def get_session():
            async with sessions() as session:
                yield session

        app = FastAPI()
        app.dependency_overrides[dependencies.get_async_session] = get_session
        app.dependency_overrides[dependencies.require_tenant_user] = lambda: state.user
        app.include_router(team_casework.router)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test/api/team/projects/assigned/",
        ) as client:
            state.client = client
            yield state
    finally:
        set_current_tenant_id(previous)
        await auth.dispose()
        await db.shutdown()


def ok(response):
    assert response.is_success, response.text
    return response.json()


@pytest.mark.asyncio
async def test_upload_notes_and_moving_documents(workspace):
    ws, client = workspace, workspace.client
    job = ok(await client.post("upload", files={"file": ("source.md", b"June meeting notes")}))
    assert job["status"] == "queued"
    ws.workers.enqueue.assert_awaited_once()
    assert ws.workers.enqueue.await_args.kwargs["pool"] == "cpu-extract"
    # Reload from disk before simulating the worker notification. The active
    # operator project and global model configuration are irrelevant.
    job_id = job["job_id"]
    restored = await ws.ingest._load_job(job_id)
    assert restored.project_id == "assigned" and restored.team_submitter == str(ws.analyst.id)
    assert restored.file_info.path.relative_to(ws.intake.storage_path).parts[0] == str(ws.analyst.tenant_id)
    assert restored.file_info.path.name == job_id + ".txt"
    ws.intake._jobs[job_id] = restored
    await ws.ingest._on_job_completed({
        "job_id": job_id,
        "result": {"file_type": "txt", "text": restored.file_info.path.read_text()},
    })
    result = ok(await client.get("jobs/" + job_id))
    assert result["status"] == "completed", restored.error
    doc = result["document_id"]
    previous = get_current_tenant_id()
    try:
        set_current_tenant_id(ws.analyst.tenant_id)
        record = await ws.documents.get_document(doc)
        assert record.project_id == "assigned"
        info = await ws.storage.get_file_info(record.storage_id)
        assert Path(info.path).parts[:2] == ("documents", str(ws.analyst.tenant_id))
        assert (await ws.storage.retrieve(record.storage_id))[0] == b"June meeting notes"
        set_current_tenant_id(uuid4())
        assert await ws.storage.get_file_info(record.storage_id) is None
    finally:
        set_current_tenant_id(previous)
    assert ok(await client.get("documents"))["total"] == 1
    page = ok(await client.get("documents/" + doc))
    assert page["text"] == "June meeting notes" and not page["truncated"]
    assert "storage_id" not in page and "metadata" not in page
    assert ok(await client.get("search?q=JUNE"))["items"][0]["document_id"] == doc
    assert ok(await client.get("search?q=%25"))["items"] == []
    assert (await client.get("documents/" + doc + "?page=2")).status_code == 404
    ws.events.emit.assert_not_awaited()

    note = ok(await client.post("notes", json={"document_id": doc, "body": "First"}))
    assert note["author_name"] == "Reader" and note["revision"] == 1
    edit = {"body": "Update", "revision": 1}
    url = "notes/" + note["id"]
    assert ok(await client.patch(url, json=edit))["revision"] == 2
    assert (await client.patch(url, json=edit)).status_code == 409
    ok(await client.post("notes", json={"body": "Project note"}))
    assert ok(await client.get("notes?limit=1"))["total"] == 2
    ws.user = ws.other
    assert (await client.patch(url, json={**edit, "revision": 2})).status_code == 404
    assert (await client.get("jobs/" + job_id)).status_code == 404
    ws.user = ws.viewer
    assert ok(await client.get("documents/" + doc))["text"] == "June meeting notes"
    assert (await client.post("notes", json={"body": "Edit"})).status_code == 403
    assert (await client.post("upload", files={"file": ("note.txt", b"Hello")})).status_code == 403
    ws.user = ws.analyst
    await ws.db.execute("UPDATE arkham_frame.documents SET project_id='elsewhere' WHERE id=:d", {"d": doc})
    assert (await client.get("documents/" + doc)).status_code == 404
    assert (await client.get("jobs/" + job_id)).status_code == 404
    assert (await client.post("notes", json={"body": "Wrong case", "document_id": doc})).status_code == 404
    assert (await client.patch(url, json={**edit, "revision": 2})).status_code == 404
    assert ok(await client.get("documents"))["total"] == 0
    assert ok(await client.get("search?q=JUNE"))["total"] == 0
    assert ok(await client.get("notes"))["total"] == 1
    assert (await client.get("http://test/api/team/projects/elsewhere/documents")).status_code == 404
    audit = await ws.db.fetch_all("SELECT actor_id, subject_id FROM arkham_auth.team_audit")
    assert any(r["actor_id"] == ws.analyst.id and r["subject_id"] == job_id for r in audit)


@pytest.mark.asyncio
async def test_upload_validation_and_live_recheck(workspace, monkeypatch):
    ws, client = workspace, workspace.client
    for filename, data, expected in (
        ("bundle.zip", b"Records", 422), ("bad.txt", b"nontext\x00", 422),
        ("empty.txt", b" \n", 422), ("large.txt", b"x" * (team_casework.MAX_UPLOAD_BYTES + 1), 413),
    ):
        assert (await client.post("upload", files={"file": (filename, data)})).status_code == expected
    original = team_casework._read_upload

    async def revoke_during_read(request):
        result = await original(request)
        await ws.db.execute("DELETE FROM arkham_auth.team_assignments WHERE analyst_id=:id",
                            {"id": str(ws.analyst.id)})
        return result

    monkeypatch.setattr(team_casework, "_read_upload", revoke_during_read)
    assert (await client.post("upload", files={"file": ("valid.txt", b"Some text")})).status_code == 404
    assert await ws.db.fetch_all("SELECT id FROM arkham_ingest.jobs") == []
    assert not list(ws.intake.storage_path.rglob("*.txt"))
    ws.workers.enqueue.assert_not_awaited()


@pytest.mark.asyncio
async def test_owner_upload_keeps_ordinary_processing_for_identical_team_text(workspace):
    ws = workspace
    content = b"June meeting notes\n" * 12
    team_job = ok(await ws.client.post("upload", files={"file": ("source.md", content)}))
    previous = get_current_tenant_id()
    try:
        set_current_tenant_id(ws.analyst.tenant_id)
        # Team jobs deliberately omit enrichment. Never return one for an
        # ordinary upload, either from the database or a rebuilt cache.
        assert team_job["job_id"] not in (await ws.ingest._load_checksums()).values()
        owner_job = await ws.intake.receive_file(BytesIO(content), "source.txt", destination="assigned")
        assert owner_job.id != team_job["job_id"]
        assert owner_job.team_submitter is None
        assert owner_job.id in (await ws.ingest._load_checksums()).values()
        duplicate = await ws.intake.receive_file(BytesIO(content), "source.txt", destination="assigned")
        assert duplicate.id == owner_job.id
    finally:
        set_current_tenant_id(previous)


@pytest.mark.asyncio
async def test_team_index_retry_reuses_saved_text_without_enrichment(workspace, monkeypatch):
    ws = workspace
    content = b"Friday interviews"
    job_id = ok(await ws.client.post("upload", files={"file": ("interviews.txt", content)}))["job_id"]
    frame = ws.ingest._frame
    parser = frame.shards["parse"]
    ordinary_parse = AsyncMock(side_effect=AssertionError("Team uploads must use local indexing"))
    monkeypatch.setattr(parser, "parse_document", ordinary_parse)
    with monkeypatch.context() as outage:
        outage.delitem(frame.shards, "parse")
        await ws.ingest._on_job_completed({
            "job_id": job_id, "result": {"file_type": "txt", "text": content.decode()},
        })
    failure = ok(await ws.client.get("jobs/" + job_id))
    assert failure["status"] == "failed"
    doc_id = failure["document_id"]
    assert ok(await ws.client.get("documents/" + doc_id))["text"] == content.decode()
    assert ok(await ws.client.get("search?q=Friday"))["total"] == 0

    # Drop the in-memory job before the installation owner's ordinary retry.
    ws.intake._jobs.pop(job_id)
    previous = get_current_tenant_id()
    try:
        set_current_tenant_id(ws.analyst.tenant_id)
        assert await ws.documents.index_document(frame, doc_id) > 0
    finally:
        set_current_tenant_id(previous)
    repaired = ok(await ws.client.get("jobs/" + job_id))
    assert repaired["status"] == "completed" and repaired["document_id"] == doc_id
    assert ok(await ws.client.get("documents"))["total"] == 1
    assert ok(await ws.client.get("search?q=Friday"))["items"][0]["document_id"] == doc_id
    ordinary_parse.assert_not_awaited()
    ws.events.emit.assert_not_awaited()
