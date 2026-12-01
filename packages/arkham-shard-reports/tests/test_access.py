"""Authorization, upgrades and exports through the Reports HTTP API."""

import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from arkham_frame.auth.dependencies import current_active_user, get_async_session
from arkham_frame.services.database import DatabaseService
from arkham_shard_reports.api import router
from arkham_shard_reports.shard import ReportsShard


def _app():
    app = FastAPI()
    app.include_router(router)
    return app


def test_every_route_requires_an_active_tenant_and_writes_require_an_analyst():
    app = _app()
    client = TestClient(app)
    tenant = SimpleNamespace(id=uuid4(), is_active=True)
    user = SimpleNamespace(role="viewer", tenant_id=tenant.id)
    session = SimpleNamespace(get=AsyncMock(return_value=tenant))
    app.dependency_overrides[get_async_session] = lambda: session
    for authenticated in (False, True):
        if authenticated:
            app.dependency_overrides[current_active_user] = lambda: user
        for route in router.routes:
            method, = route.methods
            path = route.path
            for key in route.param_convertors:
                path = path.replace("{" + key + "}", "sample")
            if authenticated and method == "GET":
                tenant.is_active = False
            else:
                tenant.is_active = True
            assert client.request(method, path).status_code == (403 if authenticated else 401), (method, path)


@pytest.fixture
def reports_db():
    url = os.environ.get("ARKHAM_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set ARKHAM_TEST_DATABASE_URL to a disposable PostgreSQL database")
    schema = "test_reports_" + uuid4().hex
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
    isolated = make_url(url).update_query_dict({"options": f"-csearch_path={schema}"})
    db = DatabaseService(SimpleNamespace(database_url=isolated.render_as_string(hide_password=False)))
    try:
        asyncio.run(db.initialize())
        shard = ReportsShard()
        shard._db = db
        asyncio.run(shard._create_schema())
        asyncio.run(shard._create_schema())  # reapply after an upgrade/restart
        yield shard
    finally:
        asyncio.run(db.shutdown())
        with engine.begin() as conn:
            conn.exec_driver_sql(f"DROP SCHEMA {schema} CASCADE")
        engine.dispose()


def test_tenant_scoped_reports_files_templates_and_schedules(reports_db, tmp_path):
    shard = reports_db
    tenants = [uuid4(), uuid4()]
    app = _app()
    app.state.reports_shard = shard
    user = SimpleNamespace(role="analyst", tenant_id=tenants[0])
    session = AsyncMock()
    session.get.side_effect = lambda model, tenant_id: SimpleNamespace(id=tenant_id, is_active=True)
    app.dependency_overrides[current_active_user] = lambda: user
    app.dependency_overrides[get_async_session] = lambda: session
    client = TestClient(app)
    prefix = "/api/reports"
    report = {"report_type": "summary", "title": "Daily <review>", "output_format": "html"}
    assert client.post(prefix + "/", json={**report, "parameters": {"endpoints": []}}).status_code == 422
    assert client.post(prefix + "/", json={**report, "parameters": {"rendered_content": "test"}}).status_code == 422
    created = client.post(prefix + "/", json=report)
    assert created.status_code == 201
    assert created.json()["status"] == "completed"
    report_url = prefix + "/" + created.json()["id"]
    assert created.json()["file_path"] == report_url + "/download"
    template = client.post(prefix + "/templates", json={
        "name": "Summary", "report_type": "summary", "description": "Brief"
    }).json()
    schedule = {"template_id": template["id"], "cron_expression": "0 9 * * 1"}
    saved_schedule = client.post(prefix + "/schedules", json=schedule).json()["id"]

    legacy_path = tmp_path / "archive.html"
    legacy_path.write_text("Archive fixture", encoding="utf-8")
    # This existing file may contain information gathered without a tenant.
    legacy = uuid4().hex
    asyncio.run(shard._db.execute(
        """INSERT INTO arkham_reports (id, report_type, title, status, output_format, tenant_id, parameters, file_path)
           VALUES (:id, 'custom', 'Historical', 'completed', 'html', :tenant, :params, :path)""",
        {"id": legacy, "tenant": str(tenants[0]), "params": '{"rendered_content":"archive fixture"}', "path": str(legacy_path)},
    ))
    ownerless = uuid4().hex
    asyncio.run(shard._db.execute(
        "INSERT INTO arkham_reports (id, report_type, title, status, output_format) VALUES (:id, 'custom', 'Unassigned', 'completed', 'html')",
        {"id": ownerless},
    ))
    assert client.get(prefix + "/" + ownerless).status_code == 404
    legacy_meta = client.get(prefix + "/" + legacy).json()
    assert legacy_meta["file_path"] is None and legacy_meta["parameters"] == {}
    assert client.get(prefix + "/" + legacy + "/content").status_code == 409
    assert client.get(prefix + "/" + legacy + "/download").status_code == 409
    assert client.delete(prefix + "/" + legacy).status_code == 204
    assert legacy_path.read_text(encoding="utf-8") == "Archive fixture"

    user.role = "viewer"
    attachment = client.get(report_url + "/download")
    assert attachment.status_code == 200 and "Daily &lt;review&gt;" in attachment.text
    assert attachment.headers["content-disposition"].startswith("attachment;")
    assert attachment.headers["x-content-type-options"] == "nosniff"
    assert client.get(report_url + "/content").json()["content"] == attachment.text
    assert client.get(prefix + "/templates/" + template["id"]).json()["name"] == "Summary"

    user.role, user.tenant_id = "analyst", tenants[1]
    assert client.get(prefix + "/").json()["items"] == []
    assert client.get(prefix + "/templates").json() == []
    assert client.get(prefix + "/schedules").json() == []
    assert client.get(prefix + "/count").json()["count"] == 0
    assert client.get(prefix + "/stats").json()["total_reports"] == 0
    for url in (report_url, report_url + "/content", report_url + "/download", prefix + "/templates/" + template["id"]):
        assert client.get(url).status_code == 404
    assert client.post(prefix + "/schedules", json=schedule).status_code == 404
    assert client.delete(prefix + "/schedules/" + saved_schedule).status_code == 404
    assert client.delete(report_url).status_code == 404

    user.tenant_id = tenants[0]
    assert client.delete(prefix + "/schedules/" + saved_schedule).status_code == 204
    assert client.delete(report_url).status_code == 204
    assert client.get(report_url + "/download").status_code == 404


@pytest.mark.asyncio
async def test_internal_calls_without_context_do_not_touch_data():
    shard = ReportsShard()
    shard._db = AsyncMock()
    for call in (shard.get_report("sample"), shard.list_reports(), shard.get_count(), shard.get_statistics(),
                 shard.get_template("sample"), shard.list_templates(), shard.list_schedules(),
                 shard.delete_schedule("sample"), shard.get_artifact("sample")):
        with pytest.raises(RuntimeError, match="tenant"):
            await call
    shard._db.fetch_one.assert_not_awaited()
    shard._db.fetch_all.assert_not_awaited()
    shard._db.execute.assert_not_awaited()
