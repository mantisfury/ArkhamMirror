"""PostgreSQL-backed fixtures. Each test owns an isolated, disposable schema."""
import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from arkham_frame.auth.dependencies import current_active_user, get_async_session
from arkham_frame.middleware.tenant import get_current_tenant_id, set_current_tenant_id
from arkham_frame.services.database import DatabaseService
from arkham_shard_templates import TemplatesShard
from arkham_shard_templates.api import router


@pytest.fixture
def user():
    return SimpleNamespace(id=uuid4(), tenant_id=uuid4(), role="analyst")


@pytest.fixture
def mock_frame():
    database_url = os.environ.get("ARKHAM_TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("Set ARKHAM_TEST_DATABASE_URL to a disposable PostgreSQL test database")
    schema = "test_templates_" + uuid4().hex
    admin = create_engine(database_url)
    with admin.begin() as conn:
        conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
    schema_url = make_url(database_url).update_query_dict({"options": f"-csearch_path={schema}"})
    db = DatabaseService(SimpleNamespace(database_url=schema_url.render_as_string(hide_password=False)))
    try:
        asyncio.run(db.initialize())
        frame = MagicMock()
        frame.get_service.side_effect = {"database": db, "events": AsyncMock(), "storage": None}.get
        yield frame
    finally:
        asyncio.run(db.shutdown())
        with admin.begin() as conn:
            conn.exec_driver_sql(f"DROP SCHEMA {schema} CASCADE")
        admin.dispose()


@pytest.fixture
def shard(mock_frame, user):
    instance = TemplatesShard()
    asyncio.run(instance.initialize(mock_frame))
    previous = get_current_tenant_id()
    set_current_tenant_id(user.tenant_id)
    try:
        yield instance
    finally:
        set_current_tenant_id(previous)
        asyncio.run(instance.shutdown())


@pytest.fixture
def app(shard, user):
    application = FastAPI()
    application.include_router(router)
    application.state.templates_shard = shard
    session = AsyncMock()

    async def active_tenant(model, tenant_id):
        return SimpleNamespace(id=tenant_id, is_active=True)

    session.get.side_effect = active_tenant
    application.dependency_overrides[current_active_user] = lambda: user
    application.dependency_overrides[get_async_session] = lambda: session
    return application


@pytest.fixture
def client(app):
    with TestClient(app) as test_client:
        yield test_client
