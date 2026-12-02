"""Isolated PostgreSQL databases for tests. Never connect to the app database."""
import os
from pathlib import Path
import uuid

import asyncpg
import psycopg2
import pytest
import pytest_asyncio
from sqlalchemy.engine import make_url


@pytest.fixture
def release_db_url():
    source = os.environ.get("ARKHAM_TEST_DATABASE_URL")
    if not source:
        pytest.skip("Set ARKHAM_TEST_DATABASE_URL to run PostgreSQL release checks")
    db = make_url(source)
    name = "arkham_access_test_" + uuid.uuid4().hex
    # A generated empty database keeps each test independent of all casework
    # and permits us to exercise the real, schema-qualified upgrade SQL.
    conn = psycopg2.connect(db.set(drivername="postgresql").render_as_string(hide_password=False))
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute("CREATE DATABASE " + name)
        try:
            yield db.set(drivername="postgresql+asyncpg", database=name)
        finally:
            with conn.cursor() as cur:
                cur.execute("DROP DATABASE " + name)
    finally:
        conn.close()


@pytest.fixture
def worker_database_url(release_db_url):
    return release_db_url.set(drivername="postgresql").render_as_string(hide_password=False)


@pytest_asyncio.fixture
async def db_pool(worker_database_url):
    # Install the shipped queue, triggers and cleanup functions. Worker tests
    # do not need the unrelated pgvector extension or a running application.
    root = Path(__file__).resolve().parents[3]
    sql = (root / "migrations/001_consolidation.sql").read_text(encoding="utf-8")
    jobs = sql[sql.index("-- STEP 4:"):sql.index("-- STEP 6:")]
    cleanup = sql[sql.index("CREATE OR REPLACE FUNCTION arkham_jobs.cleanup_stale_workers"):sql.index("-- STEP 8:")]
    async with asyncpg.create_pool(worker_database_url, min_size=1, max_size=5) as pool:
        async with pool.acquire() as conn:
            await conn.execute("CREATE SCHEMA arkham_jobs;" + jobs + cleanup)
        yield pool
