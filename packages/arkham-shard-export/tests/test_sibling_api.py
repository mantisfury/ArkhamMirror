"""Local export reads retain the requesting session and propagate access failures."""
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import RedirectResponse

from arkham_shard_export.models import ExportTarget
from arkham_shard_export.shard import ExportShard


@pytest.mark.asyncio
async def test_export_uses_local_application_and_respects_denials():
    app = FastAPI()
    shard = ExportShard()
    shard.frame = SimpleNamespace(app=app)
    calls = []

    @app.get("/api/documents/items")
    async def documents(request: Request):
        calls.append(request.headers.get("authorization"))
        if calls[-1] != "Bearer synthetic":
            raise HTTPException(401)
        return {"items": [{"id": "example-document"}]}

    @app.get("/api/claims/")
    async def claims():
        return RedirectResponse("/marker")

    @app.get("/marker")
    async def marker():
        pytest.fail("A redirect was followed")

    with pytest.raises(httpx.HTTPStatusError) as denied:
        await shard._fetch_data(ExportTarget.DOCUMENTS, {}, None)
    assert denied.value.response.status_code == 401
    rows = await shard._fetch_data(ExportTarget.DOCUMENTS, {}, None, authorization="Bearer synthetic")
    assert rows == [{"id": "example-document"}]
    assert calls == [None, "Bearer synthetic"]
    with pytest.raises(httpx.HTTPStatusError) as redirected:
        await shard._fetch_data(ExportTarget.CLAIMS, {}, None, authorization="Bearer synthetic")
    assert redirected.value.response.status_code == 307
    shard.frame.app = None
    with pytest.raises(RuntimeError, match="local application"):
        await shard._fetch_data(ExportTarget.DOCUMENTS, {}, None, authorization="Bearer synthetic")


@pytest.mark.asyncio
async def test_nested_document_export_retains_the_owning_organization(tmp_path):
    import os
    from uuid import uuid4

    from fastapi import Depends
    from sqlalchemy import create_engine
    from sqlalchemy.engine import make_url
    from arkham_frame.middleware.tenant import TenantContextMiddleware, get_current_tenant_id, set_current_tenant_id
    from arkham_frame.services.database import DatabaseService
    from arkham_shard_export.api import router

    url = os.environ.get("ARKHAM_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set ARKHAM_TEST_DATABASE_URL for the PostgreSQL export check")
    first, second = uuid4(), uuid4()
    observed = []

    async def identify(request: Request):
        tenant = {"Bearer first": first, "Bearer second": second}.get(request.headers.get("authorization"))
        if tenant is None:
            raise HTTPException(401)
        set_current_tenant_id(tenant)

    app = FastAPI(dependencies=[Depends(identify)])
    app.add_middleware(TenantContextMiddleware)
    app.include_router(router)

    @app.get("/api/documents/items")
    async def documents():
        observed.append(get_current_tenant_id())
        return {"items": [{"id": "synthetic-document"}]}

    base = make_url(url).set(drivername="postgresql+psycopg2")
    admin = create_engine(base, isolation_level="AUTOCOMMIT")
    database_name = "arkham_export_test_" + uuid4().hex
    engine = create_engine(base.set(database=database_name))
    with admin.connect() as conn:
        conn.exec_driver_sql(f'CREATE DATABASE "{database_name}"')
    try:
        shard = ExportShard()
        shard.frame = SimpleNamespace(app=app)
        shard._export_dir = str(tmp_path)
        shard._db = DatabaseService.__new__(DatabaseService)
        shard._db._engine = engine
        shard._db._connected = True
        app.state.export_shard = shard
        await shard._create_schema()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            client.headers["authorization"] = "Bearer first"
            created = await client.post("/api/export/jobs", json={"format": "json", "target": "documents"})
            assert created.status_code == 201
            job = created.json()
            assert job["status"] == "completed"
            assert observed == [first]
            assert get_current_tenant_id() is None
            path = "/api/export/jobs/" + job["id"]
            read = await client.get(path)
            assert read.status_code == 200 and read.json()["record_count"] == 1
            assert (await client.get(path + "/download")).is_success
            client.headers["authorization"] = "Bearer second"
            assert (await client.get(path)).status_code == 404
            assert (await client.get(path + "/download")).status_code == 404
        with engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT tenant_id FROM arkham_export_jobs").scalar_one() == first
        with pytest.raises(RuntimeError, match="tenant"):
            await shard.get_job_status(job["id"])
    finally:
        engine.dispose()
        with admin.connect() as conn:
            conn.exec_driver_sql(f'DROP DATABASE "{database_name}"')
        admin.dispose()
