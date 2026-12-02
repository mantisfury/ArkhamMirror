"""Casework written by a parser or operator must survive reload under its original owner."""

import os
from types import SimpleNamespace
from uuid import uuid4

import psycopg2
from psycopg2 import sql
import pytest
from sqlalchemy.engine import make_url

from arkham_frame.middleware.tenant import get_current_tenant_id, set_current_tenant_id
from arkham_frame.services.database import DatabaseService
from arkham_shard_entities import EntitiesShard


@pytest.fixture
def case_database():
    url = os.getenv("ARKHAM_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set ARKHAM_TEST_DATABASE_URL to a disposable PostgreSQL instance")
    name = "entity_test_" + uuid4().hex
    admin = psycopg2.connect(url)
    admin.autocommit = True
    try:
        with admin.cursor() as cur:
            cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            connection = make_url(url).set(database=name).render_as_string(hide_password=False)
            yield DatabaseService(SimpleNamespace(database_url=connection))
        finally:
            with admin.cursor() as cur:
                cur.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))
    finally:
        admin.close()


@pytest.mark.asyncio
async def test_parse_retry_edit_and_owner_boundaries(case_database):
    db = case_database
    await db.initialize()
    original = get_current_tenant_id()
    owner, second = uuid4(), uuid4()
    try:
        await db.execute("CREATE SCHEMA arkham_frame")
        await db.execute("CREATE TABLE arkham_frame.documents (id TEXT PRIMARY KEY, tenant_id UUID)")
        await db.execute(
            "INSERT INTO arkham_frame.documents VALUES ('a', :owner), ('b', :second), ('old', NULL)",
            {"owner": str(owner), "second": str(second)},
        )
        shard = EntitiesShard()
        shard._db = db
        await shard._create_schema()
        await db.execute("INSERT INTO arkham_entities (id, name, entity_type) VALUES ('old', 'Ada Rose', 'PERSON')")

        entities = [
            {"text": "Ada Rose", "entity_type": "PERSON", "page_number": 1},
            {"text": "Ada Rose", "entity_type": "PERSON", "page_number": 2},
            {"text": "A. Rose", "entity_type": "PERSON", "page_number": 2},
            {"text": "Hatfield Council", "entity_type": "ORGANIZATION"},
        ]
        payload = {"document_id": "a", "tenant_id": str(owner), "entities": entities, "complete": True}
        set_current_tenant_id(None)
        await shard._on_entity_extracted({**payload, "document_id": "old"})
        await shard._on_entity_extracted({**payload, "document_id": "b"})
        await shard._on_entity_extracted({"payload": payload})
        await shard._on_entity_extracted({"payload": payload})

        set_current_tenant_id(second)
        assert await shard.list_entities() == []
        await shard._on_entity_extracted({"document_id": "b", "entities": entities[:1]})
        second_entity, = await shard.list_entities()

        set_current_tenant_id(owner)
        assert await shard.get_entity(second_entity.id) is None
        assert await shard.get_entity("old") is None
        people = {entity.name: entity.id for entity in await shard.list_entities()}
        ada, alias, council = people["Ada Rose"], people["A. Rose"], people["Hatfield Council"]
        assert (await shard.get_entity(ada)).mention_count == 2
        assert len(await shard.get_entity_mentions(ada)) == 2
        relationship = {"source_entity": "A. Rose", "target_entity": "Hatfield Council", "relation_type": "WORKS_FOR"}
        for _ in range(2):
            await shard._on_relationships_extracted({**payload, "relationships": [relationship]})
        assert len(await shard.list_relationships()) == 1
        with pytest.raises(LookupError):
            await shard.merge_entity_group([alias, second_entity.id], ada)
        assert (await shard.get_entity(alias)).canonical_id is None
        result = await shard.merge_entities(alias, ada)
        assert result["mention_count"] == 3
        assert (await shard.list_relationships())[0]["source_id"] == ada
        assert (await shard.update_entity(council, {"metadata": {"reviewed": True}})).metadata["reviewed"]
        manual = await shard.create_relationship(ada, council, "MEMBER_OF")
        await shard._on_entity_extracted({**payload, "entities": []})
        await shard._on_relationships_extracted({**payload, "relationships": []})
        assert (await shard.get_entity(ada)).mention_count == 0
        assert [r["id"] for r in await shard.list_relationships()] == [manual["id"]]
        assert await shard.delete_entity(ada)
        set_current_tenant_id(second)
        assert (await shard.get_entity(second_entity.id)).mention_count == 1
        assert await db.fetch_one("SELECT id FROM arkham_entities WHERE id = 'old' AND tenant_id IS NULL")
    finally:
        set_current_tenant_id(original)
        await db.shutdown()


@pytest.mark.asyncio
async def test_claim_and_pattern_visibility_after_creation(case_database):
    from arkham_shard_claims import ClaimsShard
    from arkham_shard_patterns import PatternsShard

    db = case_database
    await db.initialize()
    original = get_current_tenant_id()
    try:
        claims, patterns = ClaimsShard(), PatternsShard()
        for shard in (claims, patterns):
            shard._db = db
            await shard._create_schema()
        set_current_tenant_id(uuid4())
        result = await claims.extract_claims_from_text("The city opened the bridge on Tuesday.")
        first, = result.claims
        assert (await claims.get_claim(first.id)).text == first.text
        pattern = await patterns.create_pattern("Bridges", "Town records")
        assert (await patterns.get_pattern(pattern.id)).name == "Bridges"
        set_current_tenant_id(uuid4())
        assert await claims.get_claim(first.id) is None
        assert await patterns.get_pattern(pattern.id) is None
    finally:
        set_current_tenant_id(original)
        await db.shutdown()


@pytest.mark.asyncio
async def test_completed_parse_timeline_replay_and_ownership(case_database):
    from arkham_shard_timeline import TimelineShard
    from arkham_shard_timeline.extraction import DateExtractor

    db = case_database
    await db.initialize()
    original = get_current_tenant_id()
    try:
        owner = uuid4()
        set_current_tenant_id(owner)
        await db.execute("CREATE SCHEMA arkham_frame")
        await db.execute("CREATE TABLE arkham_frame.documents (id TEXT PRIMARY KEY, tenant_id UUID)")
        await db.execute("CREATE TABLE arkham_frame.chunks (document_id TEXT, chunk_index INT, text TEXT)")
        await db.execute("INSERT INTO arkham_frame.documents VALUES ('a', :owner)", {"owner": str(owner)})
        await db.execute("INSERT INTO arkham_frame.chunks VALUES ('a', 0, 'London on April 15, 2024.')")
        entities = EntitiesShard()
        entities._db = db
        await entities._create_schema()
        await entities._on_entity_extracted({
            "document_id": "a", "entities": [{"text": "London", "label": "GPE"}],
        })
        timeline = TimelineShard()
        timeline.frame = SimpleNamespace(get_service=lambda _: None)
        timeline.database_service = db
        timeline.extractor = DateExtractor()
        await timeline._create_schema()
        for _ in range(2):
            await timeline._on_document_indexed({"payload": {"document_id": "a"}})
        event, = await timeline._get_events_for_document("a")
        assert event.date_start.date().isoformat() == "2024-04-15"
        assert len(event.entities) == 1
        assert (await timeline._get_events_for_entity(event.entities[0]))[0].id == event.id
        set_current_tenant_id(uuid4())
        assert await timeline._get_events_for_document("a") == []
        assert await timeline.extract_timeline("a") == []
        assert await timeline._get_events_for_entity(event.entities[0]) == []
    finally:
        set_current_tenant_id(original)
        await db.shutdown()
