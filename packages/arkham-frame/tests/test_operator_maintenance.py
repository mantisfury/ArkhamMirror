"""Operator-only maintenance contracts and a disposable PostgreSQL reset check."""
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
from arkham_shard_dashboard.api import router as dashboard_router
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
