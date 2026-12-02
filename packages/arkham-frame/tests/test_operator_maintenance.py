"""Operator-only maintenance contracts and a disposable PostgreSQL reset check."""
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from arkham_frame.auth import dependencies
from arkham_frame.auth.dependencies import current_active_user, get_async_session
from arkham_frame.auth.models import Installation, Tenant, User
from arkham_frame.services.database import DatabaseService
from arkham_frame.services.workers import WorkerService
from arkham_shard_dashboard.api import router as dashboard_router
from arkham_shard_dashboard.shard import DashboardShard
from arkham_shard_settings.api import router as settings_router


@pytest.fixture
def operator_app():
    app = FastAPI()
    app.include_router(settings_router)
    app.include_router(dashboard_router)
    return app


def test_maintenance_and_job_data_require_a_session(operator_app):
    with TestClient(operator_app) as client:
        assert client.get("/api/dashboard/jobs").status_code == 401
        assert client.get("/api/settings/").status_code == 401
        assert client.post("/api/dashboard/database/reset", json={"confirm": False}).status_code == 401
        assert client.post("/api/settings/data/clear-database").status_code == 401


def test_maintenance_denies_org_admin_and_multi_org_owner(operator_app):
    user = SimpleNamespace(tenant_id=uuid4(), role="admin", is_superuser=False)
    session = AsyncMock()
    session.get.return_value = SimpleNamespace(is_active=True)
    session.scalar.return_value = None
    operator_app.dependency_overrides[current_active_user] = lambda: user
    operator_app.dependency_overrides[get_async_session] = lambda: session
    with TestClient(operator_app) as client:
        for owner in (False, True):
            user.is_superuser = owner
            assert client.get("/api/dashboard/jobs").status_code == 403
            assert client.post("/api/settings/data/clear-database").status_code == 403


async def _queue_headers(session, actor):
    """Issue a real session before changing the installation's eligibility."""
    if actor == "anonymous":
        return {}
    tenant = Tenant(id=uuid4(), name="Local", slug="local")
    owner = actor in ("owner", "multi_org_owner", "inactive_org_owner")
    user = User(
        tenant=tenant, role="admin" if owner else actor, is_superuser=owner,
        email="queue@example.org", hashed_password="unused",
    )
    installation = await session.get(Installation, 1)
    installation.claimed = True
    installation.legacy_tenant_id = tenant.id
    session.add(user)
    await session.commit()
    token = await dependencies.get_jwt_strategy(session).write_token(user)
    if actor == "multi_org_owner":
        session.add(Tenant(name="Another organization", slug="other"))
    elif actor == "inactive_org_owner":
        tenant.is_active = False
    await session.commit()
    return {"Authorization": "Bearer " + token}


@pytest.mark.asyncio
@pytest.mark.parametrize("actor, expected", [
    ("anonymous", 401), ("viewer", 403), ("analyst", 403), ("admin", 403),
    ("multi_org_owner", 403), ("inactive_org_owner", 403), ("owner", 200),
])
async def test_local_job_results_and_cancellation(
    operator_app, release_db_url, db_pool, monkeypatch, actor, expected,
):
    """Exercise Dashboard's own guard, including results returned by the job list."""
    workers = WorkerService(None)
    workers.set_db_pool(db_pool)
    dashboard = DashboardShard()
    await dashboard.initialize(SimpleNamespace(workers=workers))
    monkeypatch.setattr("arkham_shard_dashboard.api.get_dashboard_shard", lambda: dashboard)
    await db_pool.execute("""
        INSERT INTO arkham_jobs.jobs (id, pool, status, payload, result) VALUES
          ('waiting-job', 'cpu-light', 'pending', '{"text":"private-input"}', NULL),
          ('finished-job', 'cpu-light', 'completed', '{}', '{"text":"private-result"}')
    """)
    snapshot = "SELECT * FROM arkham_jobs.jobs ORDER BY id"
    before = await db_pool.fetch(snapshot)

    engine = create_async_engine(release_db_url)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(dependencies, "engine", engine)
    monkeypatch.setattr(dependencies, "async_session_maker", maker)
    try:
        await dependencies.create_db_and_tables()
        async with maker() as session:
            headers = await _queue_headers(session, actor)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=operator_app),
            base_url="http://test/api/dashboard/", headers=headers,
        ) as client:
            listed = await client.get("jobs")
            cancelled = await client.post("jobs/cancel", json={"job_id": "waiting-job"})
        assert listed.status_code == expected
        assert cancelled.status_code == expected
        after = await db_pool.fetch(snapshot)
        if expected != 200:
            for response in (listed, cancelled):
                for marker in ("waiting-job", "finished-job", "private-input", "private-result"):
                    assert marker not in response.text
            assert after == before
        else:
            jobs = {job["id"]: job for job in listed.json()["jobs"]}
            assert jobs["waiting-job"]["payload"] == {"text": "private-input"}
            assert jobs["finished-job"]["result"] == {"text": "private-result"}
            assert cancelled.json() == {"success": True, "job_id": "waiting-job"}
            finished, waiting = after
            assert finished == before[0]
            assert waiting["status"] == "failed"
            assert waiting["last_error"] == "Cancelled by user"
            assert waiting["completed_at"] is not None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_case_reset_preserves_identity_and_rolls_back_on_external_dependency():
    """Never perform maintenance on the database supplied by the test runner."""
    supplied = os.environ.get("ARKHAM_TEST_DATABASE_URL")
    if not supplied:
        pytest.skip("Set ARKHAM_TEST_DATABASE_URL for the PostgreSQL maintenance check")
    database_name = "arkham_reset_test_" + uuid4().hex
    base = make_url(supplied).set(drivername="postgresql+psycopg2")
    admin = create_engine(base, isolation_level="AUTOCOMMIT")
    engine = create_engine(base.set(database=database_name))
    try:
        with admin.connect() as conn:
            conn.exec_driver_sql(f'CREATE DATABASE "{database_name}"')
        try:
            with engine.begin() as conn:
                conn.exec_driver_sql("CREATE SCHEMA arkham_auth")
                conn.exec_driver_sql("CREATE SCHEMA arkham_frame")
                conn.exec_driver_sql("CREATE TABLE arkham_auth.installation (id int PRIMARY KEY)")
                conn.exec_driver_sql("CREATE TABLE arkham_frame.documents (id int PRIMARY KEY)")
                conn.exec_driver_sql("CREATE TABLE public.arkham_items (id int PRIMARY KEY)")
                conn.exec_driver_sql("CREATE TABLE public.arkham_settings (id int PRIMARY KEY)")
                for table in ("arkham_auth.installation", "arkham_frame.documents",
                              "public.arkham_items", "public.arkham_settings"):
                    conn.exec_driver_sql(f"INSERT INTO {table} VALUES (1)")
                conn.exec_driver_sql("CREATE TABLE public.external_ref (doc int REFERENCES arkham_frame.documents)")
            service = DatabaseService(None)
            service._engine = engine
            service._connected = True
            assert (await service.reset_database())["success"] is False
            with engine.begin() as conn:
                assert conn.exec_driver_sql("SELECT id FROM arkham_frame.documents").scalar_one() == 1
                assert conn.exec_driver_sql("SELECT id FROM public.arkham_items").scalar_one() == 1
                conn.exec_driver_sql("DROP TABLE public.external_ref")
            assert (await service.reset_database(include_public=False))["tables_cleared"] == 1
            with engine.connect() as conn:
                assert conn.exec_driver_sql("SELECT count(*) FROM arkham_frame.documents").scalar_one() == 0
                assert conn.exec_driver_sql("SELECT id FROM public.arkham_items").scalar_one() == 1
            assert (await service.reset_database())["tables_cleared"] == 2
            with engine.connect() as conn:
                assert conn.exec_driver_sql("SELECT count(*) FROM public.arkham_items").scalar_one() == 0
                assert conn.exec_driver_sql("SELECT id FROM public.arkham_settings").scalar_one() == 1
                assert conn.exec_driver_sql("SELECT id FROM arkham_auth.installation").scalar_one() == 1
        finally:
            engine.dispose()
            with admin.connect() as conn:
                conn.exec_driver_sql(f'DROP DATABASE "{database_name}"')
    finally:
        admin.dispose()
