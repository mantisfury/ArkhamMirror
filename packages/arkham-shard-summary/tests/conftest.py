"""Real source rows and summary persistence, isolated from the application DB."""
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from arkham_frame.middleware.tenant import get_current_tenant_id, set_current_tenant_id
from arkham_frame.services.database import DatabaseService


@pytest.fixture(scope="session")
def summary_db_url():
    url = os.getenv("ARKHAM_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set ARKHAM_TEST_DATABASE_URL to run Summary persistence tests")
    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    name = "summary_test_" + uuid4().hex
    with admin.connect() as conn:
        conn.exec_driver_sql(f"CREATE DATABASE {name}")
        try:
            yield make_url(url).set(database=name).render_as_string(hide_password=False)
        finally:
            conn.exec_driver_sql(f"DROP DATABASE {name}")
    admin.dispose()


@pytest.fixture
def owner():
    previous = get_current_tenant_id()
    tenant = uuid4()
    set_current_tenant_id(tenant)
    try:
        yield str(tenant)
    finally:
        set_current_tenant_id(previous)


@pytest_asyncio.fixture
async def database(summary_db_url, owner):
    db = DatabaseService(SimpleNamespace(database_url=summary_db_url))
    await db.initialize()
    try:
        await db.execute("CREATE SCHEMA IF NOT EXISTS arkham_frame")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS arkham_frame.documents
            (id text, tenant_id uuid, filename text, metadata jsonb)
        """)
        for n in (*range(10), 123, 456, 789):
            await db.execute("""
                INSERT INTO arkham_frame.documents VALUES
                (:id, :owner, 'invoice.txt',
                 '{"content": "One invoice was received on April 15. It lists six crates."}')
            """, {"id": f"doc-{n}", "owner": owner})
        yield db
    finally:
        await db.shutdown()
