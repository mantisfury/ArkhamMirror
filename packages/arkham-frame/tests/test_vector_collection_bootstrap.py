"""PostgreSQL/pgvector integration coverage for fresh and existing vector schemas."""
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import psycopg2
from psycopg2 import sql
import pytest
from sqlalchemy.engine import make_url

from arkham_frame.services.vectors import VectorDimensionError, VectorService


MIGRATION = (Path(__file__).resolve().parents[3] / "migrations" / "001_consolidation.sql").read_text(encoding="utf-8")


@pytest.fixture
def database(monkeypatch):
    """Use a new database because the shipped SQL owns fixed schema names."""
    test_url = os.environ.get("ARKHAM_TEST_DATABASE_URL")
    if not test_url:
        pytest.skip("Set ARKHAM_TEST_DATABASE_URL to a pgvector test server with CREATEDB")
    monkeypatch.delenv("EMBED_MODEL", raising=False)
    url = make_url(test_url).set(drivername="postgresql")
    name = "test_arkham_vectors_" + uuid4().hex
    admin = psycopg2.connect(url.render_as_string(hide_password=False))
    admin.autocommit = True
    with admin.cursor() as cursor:
        cursor.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    dsn = url.set(database=name).render_as_string(hide_password=False)
    conn = psycopg2.connect(dsn)
    conn.autocommit = True
    try:
        with conn.cursor() as cursor:
            cursor.execute(MIGRATION)
            yield dsn, cursor
    finally:
        conn.close()
        with admin.cursor() as cursor:
            cursor.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))
        admin.close()


@pytest.mark.asyncio
async def test_fresh_exact_collections_and_search_survive_restart(database):
    dsn, cursor = database
    cursor.execute("SELECT DISTINCT vector_size, index_type FROM arkham_vectors.collections")
    assert cursor.fetchall() == [(384, "none")]
    service = VectorService(SimpleNamespace(database_url=dsn))
    await service.initialize()
    try:
        assert len(await service.list_collections()) == 3
        await service.upsert_single("arkham_documents", "installed", [1.0] + [0.0] * 383)
        project = await service.create_collection("documents", 3, project_id="demo")
        assert project.index_type == "none"
        for name, vector in [("left", [1, 0, 0]), ("right", [0, 1, 0])]:
            assert await service.upsert_single(project.name, name, vector)
        assert (await service.reindex_collection(project.name))["status"] == "skipped"
        # An existing operator setting and every embedding must survive a rerun.
        cursor.execute("UPDATE arkham_vectors.collections SET probes=23 WHERE name='arkham_documents'")
        cursor.execute(MIGRATION)
    finally:
        await service.shutdown()

    await service.initialize()
    try:
        assert (await service.get_collection("arkham_documents")).probes == 23
        assert [result.id for result in await service.search("arkham_documents", [1.0] + [0.0] * 383)] == ["installed"]
        results = await service.search(project.name, [1, 0, 0])
        assert [(result.id, result.score) for result in results] == [("left", 1.0), ("right", 0.0)]
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_fixed_dimension_indexes_and_existing_vectors_are_preserved(database):
    dsn, cursor = database
    # Reconstruct the older fixed-column layout, including an explicit opt-out of indexing.
    cursor.execute("ALTER TABLE arkham_vectors.embeddings ALTER COLUMN embedding TYPE vector(3)")
    cursor.execute("UPDATE arkham_vectors.collections SET index_type='ivfflat', vector_size=3, lists=10")
    cursor.execute("UPDATE arkham_vectors.collections SET index_type='none', probes=17 WHERE name='arkham_entities'")
    cursor.execute("""INSERT INTO arkham_vectors.embeddings (id, collection, embedding)
                      VALUES ('retained', 'arkham_documents', '[1,0,0]')""")
    cursor.execute(MIGRATION)
    cursor.execute(MIGRATION)
    cursor.execute("""SELECT to_regclass('arkham_vectors.idx_ivfflat_arkham_documents') IS NOT NULL,
                             to_regclass('arkham_vectors.idx_ivfflat_arkham_entities') IS NULL""")
    assert cursor.fetchone() == (True, True)

    service = VectorService(SimpleNamespace(database_url=dsn))
    await service.initialize()
    try:
        info = await service.get_collection("arkham_entities")
        assert (info.vector_size, info.index_type, info.probes) == (3, "none", 17)
        assert (await service.reindex_collection(info.name))["status"] == "skipped"
        assert (await service.create_collection("project_data", 3)).index_type == "ivfflat"
        with pytest.raises(VectorDimensionError):
            await service.create_collection("incompatible", 5)
        assert not await service.collection_exists("incompatible")
        assert await service.upsert_single("arkham_documents", "new", [0, 1, 0])
        assert (await service.reindex_collection("arkham_documents"))["status"] == "success"
        assert [r.id for r in await service.search("arkham_documents", [1, 0, 0])] == ["retained", "new"]
        cursor.execute("""SELECT indisvalid FROM pg_index
                          WHERE indexrelid = 'arkham_vectors.idx_ivfflat_arkham_documents'::regclass""")
        assert cursor.fetchone() == (True,)
    finally:
        await service.shutdown()
