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


@pytest.mark.asyncio
async def test_evidence_chain_persistence_and_verification(case_database):
    from arkham_shard_provenance import ProvenanceShard

    db = case_database
    await db.initialize()
    original = get_current_tenant_id()
    try:
        set_current_tenant_id(uuid4())
        shard = ProvenanceShard()
        shard._db = db
        await shard._create_schema()
        chain = await shard.create_chain(title="Bridges")
        assert (await shard.verify_chain(chain["id"]))["verified"] is False
        a = await shard.create_artifact("document", "d", "arkham_frame.documents")
        b = await shard.create_artifact("claim", "c", "arkham_claims")
        await shard.add_link(chain["id"], a["id"], b["id"], "derived_from")
        assert (await shard.verify_chain(chain["id"]))["verified"] is True
        assert (await shard.get_lineage(b["id"], direction="upstream"))["ancestor_count"] == 1
        assert (await shard.get_lineage(b["id"], direction="downstream"))["ancestor_count"] == 0
        set_current_tenant_id(uuid4())
        assert await shard.list_chains() == []
        with pytest.raises(LookupError):
            await shard.verify_chain(chain["id"])
    finally:
        set_current_tenant_id(original)
        await db.shutdown()


@pytest.mark.asyncio
async def test_contradiction_persistence_and_ownership(case_database):
    from arkham_shard_contradictions import ContradictionsShard
    from arkham_shard_contradictions.models import Contradiction, ContradictionStatus
    from arkham_shard_contradictions.storage import ContradictionStore

    db = case_database
    await db.initialize()
    original = get_current_tenant_id()
    try:
        set_current_tenant_id(uuid4())
        shard = ContradictionsShard()
        shard._db_service = db
        await shard._create_schema()
        store = ContradictionStore(db)
        await store.create(Contradiction("c", "d1", "d2", "blue", "green"))
        await store.update_status("c", ContradictionStatus.CONFIRMED)
        assert (await store.get("c")).status == ContradictionStatus.CONFIRMED
        assert len(await store.get_by_document("d2")) == 1
        assert (await store.get_statistics())["total_contradictions"] == 1
        set_current_tenant_id(uuid4())
        assert await store.get_by_document("d2") == []
        assert await store.get("c") is None
        assert (await store.get_statistics())["total_contradictions"] == 0
    finally:
        set_current_tenant_id(original)
        await db.shutdown()


@pytest.mark.asyncio
async def test_index_failure_recovery_and_ocr_retry(case_database, tmp_path, monkeypatch):
    from io import BytesIO
    from unittest.mock import AsyncMock, Mock

    from fastapi import HTTPException

    from arkham_frame.services.documents import DocumentService, DocumentNotFoundError
    from arkham_shard_ingest import IngestShard, api as ingest_api
    from arkham_shard_ingest.intake import IntakeManager, JobDispatcher
    from arkham_shard_ingest.models import JobStatus
    from arkham_shard_ocr import OCRShard
    from arkham_shard_parse import ParseShard
    from arkham_shard_parse.chunker import TextChunker

    db = case_database
    await db.initialize()
    original = get_current_tenant_id()
    owner = uuid4()
    try:
        set_current_tenant_id(owner)
        storage = Mock(store=AsyncMock(return_value="original-file"))
        documents = DocumentService(db=db, storage=storage)
        await documents.initialize()
        ingest = IngestShard()
        ingest._db = db
        services = {"documents": documents, "database": db}
        frame = SimpleNamespace(get_service=services.get, shards={"ingest": ingest}, active_project_id=None)
        ingest._frame = frame
        await ingest._create_schema()
        intake = IntakeManager(tmp_path, shard=ingest)
        ingest.intake_manager = intake
        ingest.job_dispatcher = JobDispatcher(None, intake)
        monkeypatch.setattr(ingest_api, "_intake_manager", intake)
        monkeypatch.setattr(ingest_api, "_job_dispatcher", ingest.job_dispatcher)
        source = b"Reading room records are available. " * 4
        job = await intake.receive_file(BytesIO(source), "room.txt")
        await ingest._on_job_completed({"job_id": job.id, "result": {"text": source.decode()}})
        assert job.status == JobStatus.FAILED and "Parse" in job.error
        doc_id = job.result["document_id"]

        async def state():
            return await db.fetch_one(
                "SELECT status, error, chunk_count FROM arkham_frame.documents WHERE id = :id",
                {"id": doc_id},
            )

        assert (await state())["status"] == "failed"
        assert (await ingest_api.list_jobs("failed", 10))["jobs"][0]["job_id"] == job.id
        intake._jobs.clear()
        intake._checksums.clear()
        duplicate = await intake.receive_file(BytesIO(source), "room.txt")
        assert duplicate.id == job.id and duplicate.status == JobStatus.FAILED
        assert not await ingest.job_dispatcher.dispatch(duplicate)

        parser = ParseShard()
        parser._frame = frame
        frame.shards["parse"] = parser
        parser.ner_extractor = Mock(extract=Mock(return_value=[]))
        parser.date_extractor = Mock(extract=Mock(return_value=[]))
        parser.relation_extractor = Mock(extract=Mock(return_value=[]))
        parser.chunker = TextChunker(method="sentence")
        # A parser that reports success without writing chunks is not sufficient.
        with monkeypatch.context() as patch:
            patch.setattr(parser, "parse_document", AsyncMock(
                return_value={"total_chunks": 1, "chunks_saved": 1},
            ))
            with pytest.raises(HTTPException) as exc:
                await ingest_api.retry_job(job.id)
            assert exc.value.status_code == 409
            assert (await state())["status"] == "failed"
        intake._jobs.clear()
        assert (await ingest_api.retry_job(job.id))["status"] == "completed"
        assert (await state()) == {"status": "processed", "error": None, "chunk_count": 1}

        # A failed index write after successful manual OCR must surface on both
        # the document and the intake queue. Never replace the original file.
        ocr = OCRShard()
        ocr._frame = frame
        with monkeypatch.context() as patch:
            patch.setattr(documents, "replace_document_chunks", AsyncMock(side_effect=RuntimeError))
            outcome = await ocr._save_document_ocr(documents, None, {
                "document_id": doc_id, "status": "completed",
                "page_results": [{"page": 1, "text": "Corrected text."}],
            })
        assert outcome["status"] == "failed" and "indexing" in outcome["error"]
        assert (await state())["status"] == "failed"
        assert (await ingest._load_job(job.id)).status == JobStatus.FAILED

        set_current_tenant_id(uuid4())
        with pytest.raises(DocumentNotFoundError):
            await documents.index_document(frame, doc_id)
        with pytest.raises(HTTPException) as exc:
            await ingest_api.retry_job(job.id)
        assert exc.value.status_code == 404
        set_current_tenant_id(owner)

        # Optional metadata can fail independently of a usable keyword index.
        parser.ner_extractor.extract.side_effect = RuntimeError
        assert await documents.index_document(frame, doc_id) == 1
        assert (await state())["status"] == "processed"
        assert "incomplete" in (await state())["error"]
        assert (await ingest._load_job(job.id)).error is None
        parser.ner_extractor.extract.side_effect = None
        assert await documents.index_document(frame, doc_id) == 1
        assert (await state())["error"] is None
        chunks = await documents.get_document_chunks(doc_id)
        assert [c.text for c in chunks] == ["Corrected text."]
        assert await db.fetch_one("SELECT COUNT(*) AS n FROM arkham_frame.documents") == {"n": 1}
        # A previously "completed" job from an old installation may lack an
        # actual index. Uploading it again must neither hide that nor duplicate it.
        await db.execute("DELETE FROM arkham_frame.chunks WHERE document_id=:id", {"id": doc_id})
        stale = await intake.receive_file(BytesIO(source), "room.txt")
        assert stale.id == job.id and stale.status == JobStatus.FAILED
        assert (await ingest_api.retry_job(job.id))["status"] == "completed"
        storage.store.assert_awaited_once()
        assert job.file_info.path.read_bytes() == source
    finally:
        set_current_tenant_id(original)
        await db.shutdown()
