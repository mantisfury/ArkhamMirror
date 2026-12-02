"""Stored page, chunk and search integration on an isolated pgvector database."""
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import psycopg2
from psycopg2 import sql
import pytest
from sqlalchemy.engine import make_url

from arkham_frame.services.vectors import VectorService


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
async def test_index_ownership_survives_project_upgrade_and_restart(database, monkeypatch):
    """Keep a case's stored vectors with their verified documents and organization."""
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock

    from arkham_frame.frame import ArkhamFrame
    from arkham_frame.middleware.tenant import get_current_tenant_id, set_current_tenant_id
    from arkham_frame.services.database import DatabaseService
    from arkham_frame.services.documents import DocumentService
    from arkham_frame.services.projects import ProjectService
    from arkham_shard_embed import api as embed_api
    from arkham_shard_embed.storage import VectorStore
    from arkham_shard_embed.workers.embed_worker import EmbedWorker
    from arkham_shard_search.engines import SemanticSearchEngine
    from arkham_shard_search.models import SearchQuery

    dsn, cursor = database
    config = SimpleNamespace(database_url=dsn)
    orgs = (uuid4(), uuid4())
    query = [1.0] + [0.0] * 383
    passage = [0.8, 0.6] + [0.0] * 382
    records = {}

    # 2.2.0 projects had globally unique names and no owner.
    cursor.execute("""
        CREATE TABLE arkham_frame.projects (
            id VARCHAR(36) PRIMARY KEY, name VARCHAR(255) NOT NULL UNIQUE,
            description TEXT DEFAULT '', created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            settings JSONB DEFAULT '{}', metadata JSONB DEFAULT '{}'
        );
        INSERT INTO arkham_frame.projects (id,name) VALUES ('legacy','Legacy');
    """)

    @asynccontextmanager
    async def running():
        before = get_current_tenant_id()
        monkeypatch.setattr("arkham_frame.frame._frame_instance", None)
        frame = ArkhamFrame()
        frame.db = DatabaseService(config)
        frame.documents = DocumentService(frame.db)
        frame.projects = ProjectService(frame.db)
        frame.vectors = VectorService(config)
        try:
            for service in (frame.db, frame.documents, frame.projects, frame.vectors):
                await service.initialize()
            monkeypatch.setattr(frame.vectors, "embed_text", AsyncMock(return_value=query))
            monkeypatch.setattr(embed_api, "_frame", frame)
            monkeypatch.setattr(embed_api, "_db_service", frame.db)
            monkeypatch.setattr(embed_api, "_vector_store", VectorStore(frame.vectors))
            monkeypatch.setattr(embed_api, "_embedding_manager", object())
            yield frame
        finally:
            set_current_tenant_id(before)
            await frame.vectors.shutdown()
            await frame.db.shutdown()

    async def verify(frame):
        engine = SemanticSearchEngine(frame.vectors, database_service=frame.db, frame=frame)
        for org, other in (orgs, orgs[::-1]):
            set_current_tenant_id(org)
            case, doc, _, point = records[org]
            foreign_case, foreign_doc, _, _ = records[other]
            assert frame.active_project_id == case
            assert not await frame.set_active_project(foreign_case)
            assert not await frame.set_active_project("legacy")
            assert (await embed_api.get_document_embeddings(foreign_doc))["count"] == 0
            for selection in (case, None):
                assert await frame.set_active_project(selection)
                hits = await engine.search(SearchQuery("Harbor"))
                assert hits.total == 1 and hits[0].doc_id == doc
                assert hits[0].score == pytest.approx(0.8)
                assert not await engine.find_similar(foreign_doc)
                nearest = await embed_api.find_nearest(embed_api.NearestRequestBody(query=query))
                assert nearest.success and [n["id"] for n in nearest.neighbors] == [point]
            assert await frame.set_active_project(case)
        set_current_tenant_id(None)
        assert not await engine.search(SearchQuery("Harbor"))

    async with running() as frame:
        worker = EmbedWorker(database_url=dsn)
        worker._db_pool = frame.vectors._pool
        for org in orgs:
            set_current_tenant_id(org)
            case = (await frame.projects.create_project("Witnesses")).id
            assert await frame.set_active_project(case)
            doc = (await frame.documents.create_document("report.txt", b"Harbor", project_id=case)).id
            chunk = (await frame.documents.add_chunk(doc, 0, "Harbor", 0, 6)).id
            point, = await worker._store_embeddings([passage], doc, [chunk], 384, "fixture")
            cursor.execute("SELECT payload->>'tenant_id' FROM arkham_vectors.embeddings WHERE id=%s", (point,))
            assert cursor.fetchone() == (str(org),)
            records[org] = case, doc, chunk, point
        await verify(frame)

        # The original project index used doc_id and encoded JSON without a tenant.
        case, doc, chunk, point = records[orgs[1]]
        collection = await frame.vectors.create_collection("documents", 384, project_id=case)
        cursor.execute("""
            UPDATE arkham_vectors.embeddings SET collection=%s,
                payload=to_jsonb(jsonb_build_object('doc_id',%s,'chunk_id',%s)::text)
            WHERE id=%s
        """, (collection.name, doc, chunk, point))
        # A newer, conflicting record must never supersede the correct vector.
        for metadata in ({"tenant_id": str(orgs[0])}, {"tenant_id": None}, {"doc_id": records[orgs[0]][1]}):
            await frame.vectors.upsert_single("arkham_documents", str(uuid4()), query,
                                             {"document_id": doc, "chunk_id": chunk, **metadata})
        await frame.vectors.upsert_single("arkham_documents", chunk, query, {})
        # Global cannot infer the owner of an old case index from a linked
        # document, or of an unowned document from an index.
        legacy = await frame.vectors.create_collection("documents", 384, project_id="legacy")
        for name, owner, collection_name in (("old", str(orgs[1]), legacy.name),
                                             ("unassigned", None, "arkham_documents")):
            cursor.execute("""INSERT INTO arkham_frame.documents (id,filename,tenant_id,project_id)
                              VALUES (%s,'old.txt',%s,'legacy')""", (name, owner))
            old_chunk = str(uuid4())
            cursor.execute("""INSERT INTO arkham_frame.chunks (id,document_id,chunk_index,text)
                              VALUES (%s,%s,0,'Harbor')""", (old_chunk, name))
            await frame.vectors.upsert_single(collection_name, name, query,
                                             {"doc_id": name, "chunk_id": old_chunk})
        await verify(frame)

    cursor.execute(MIGRATION)
    async with running() as frame:
        await verify(frame)


@pytest.mark.asyncio
async def test_reparse_case_and_search(database, monkeypatch):
    """Use fixed vectors to test storage and retrieval independently of model downloads."""
    from datetime import datetime
    from unittest.mock import AsyncMock, Mock

    from arkham_frame.middleware.tenant import get_current_tenant_id, set_current_tenant_id
    from arkham_frame.services.database import DatabaseService
    from arkham_frame.services.documents import DocumentService
    from arkham_frame.services.entities import EntityService
    from arkham_frame.services.projects import ProjectService
    from arkham_shard_documents.shard import DocumentsShard
    from arkham_shard_embed import api as embed_api
    from arkham_shard_embed.shard import EmbedShard
    from arkham_shard_embed.workers.embed_worker import EmbedWorker
    from arkham_shard_embed.storage import VectorStore
    from arkham_shard_parse.shard import ParseShard
    from arkham_shard_parse.chunker import TextChunker
    from arkham_shard_parse.models import EntityMention, EntityType
    from arkham_shard_search.engines import SemanticSearchEngine, KeywordSearchEngine, HybridSearchEngine
    from arkham_shard_search.models import SearchQuery, SearchFilters, SortBy, SortOrder, DateRangeFilter

    dsn, cursor = database
    config = SimpleNamespace(database_url=dsn)
    db = DatabaseService(config)
    vectors = VectorService(config)
    before = get_current_tenant_id()
    owner = uuid4()
    try:
        await db.initialize()
        await vectors.initialize()
        documents = DocumentService(db=db)
        entities = EntityService(db=db)
        await documents.initialize()
        await ProjectService(db).initialize()
        await entities.initialize()
        services = {"database": db, "documents": documents, "entities": entities, "vectors": vectors}
        frame = SimpleNamespace(documents=documents, active_project_id="a", shards={},
                                get_service=services.get, get_collection_name=lambda _: "arkham_documents")
        cursor.execute("CREATE TABLE arkham_entity_mentions(document_id text, entity_id text, tenant_id uuid)")
        for doc, case, tenant in [
            ("report", "a", owner), ("unindexed", "a", owner),
            ("other-case", "b", owner), ("other-org", "a", uuid4()),
        ]:
            cursor.execute("""
                INSERT INTO arkham_frame.documents(id, filename, mime_type, tenant_id, project_id, created_at)
                VALUES (%s,%s,'text/plain',%s,%s,'2020-01-02')
            """, (doc, doc+'.txt', str(tenant), case))
            if doc != "report":
                cursor.execute("""
                    INSERT INTO arkham_frame.chunks(id,document_id,chunk_index,text)
                    VALUES (%s,%s,0,'Harbor')
                """, ('c-'+doc, doc))
        cursor.execute("INSERT INTO arkham_entity_mentions VALUES ('report','person',%s)", (str(owner),))

        set_current_tenant_id(owner)
        await documents.set_document_page_text("report", {1: "Ada Harbor.", 2: "Ada Lake."})
        docs = DocumentsShard()
        docs._frame, docs._db = frame, db
        doc = await docs.update_document("report", title="Interview", tags=["review"])
        assert doc.title == "Interview" and doc.filename == "report.txt" and doc.tags == ["review"]
        assert await docs.get_document_count(search="Interview") == 1
        assert await docs.get_document_count() == 2
        assert await docs.get_document("other-org") is None

        parser = ParseShard()
        parser._frame = frame
        frame.shards["parse"] = parser
        parser.chunker = TextChunker(method="sentence")
        parser.ner_extractor = Mock()
        parser.ner_extractor.extract.side_effect = lambda *_: [
            EntityMention("Ada", EntityType.PERSON, 0, 3, 0.95)]
        parser.date_extractor = Mock(extract=Mock(return_value=[]))
        parser.relation_extractor = Mock(extract=Mock(return_value=[]))

        embed = EmbedShard()
        embed.frame = frame
        emb = [1.0] + [0.0] * 383
        embed.embedding_manager = Mock(
            get_model_info=Mock(return_value=SimpleNamespace(name="fixture", dimensions=384)),
            embed_batch=Mock(side_effect=lambda texts, **_: [emb for _ in texts]),
            embed_text=Mock(return_value=emb),
        )
        frame.shards["embed"] = embed
        seen = {}
        async def notify(event, payload, **_):
            assert get_current_tenant_id() == owner
            if event.startswith("parse."):
                assert payload["tenant_id"] == str(owner)
                seen[event] = payload
            if event == "parse.document.completed":
                await embed._on_parse_completed({"payload": payload})

        services["events"] = Mock(emit=AsyncMock(side_effect=notify))
        set_current_tenant_id(None)
        original = await parser.parse_document("report")
        again = await parser.parse_document("report")
        assert get_current_tenant_id() is None
        set_current_tenant_id(owner)
        assert await documents.index_document(frame, "report") == 2
        assert seen["parse.entity.extracted"]["complete"]
        assert seen["parse.relationships.extracted"]["complete"]
        assert again["chunk_ids"] == original["chunk_ids"] and len(original["chunk_ids"]) == 2
        assert again["entity_ids"] == original["entity_ids"] and len(original["entity_ids"]) == 2
        chunks = await documents.get_document_chunks("report")
        assert [c.chunk_index for c in chunks] == [0, 1]
        assert all(c.vector_id for c in chunks)
        assert (await docs.get_document("report")).chunk_count == 2
        worker = EmbedWorker(database_url=dsn)
        worker._db_pool = vectors._pool
        ids = await worker._store_embeddings([emb], "report", [chunks[0].id], 384, "fixture")
        assert ids == [chunks[0].vector_id]
        with pytest.raises(ValueError, match="changed"):
            await worker._store_embeddings([emb], "report", ["invalid-chunk"], 384, "fixture")
        cursor.execute("SELECT jsonb_typeof(payload) FROM arkham_vectors.embeddings")
        assert cursor.fetchall() == [("object",), ("object",)]
        # Some earlier releases encoded the object inside a JSON string.
        cursor.execute("UPDATE arkham_vectors.embeddings SET payload=to_jsonb(payload::text)")
        for key, value in [("_frame", frame), ("_db_service", db),
                           ("_embedding_manager", embed.embedding_manager), ("_vector_store", VectorStore(vectors))]:
            monkeypatch.setattr(embed_api, key, value)
        assert (await embed_api.get_document_embeddings("report"))["count"] == 2
        assert (await embed_api.get_documents_for_embedding(10, 0, True))["total"] == 1
        assert (await embed_api.get_cache_stats())["total_chunks"] == 3
        nearest = await embed_api.find_nearest(embed_api.NearestRequestBody(query=emb))
        assert nearest.total == 2

        sem = SemanticSearchEngine(vectors, database_service=db, frame=frame)
        kw = KeywordSearchEngine(db, frame=frame)
        hybrid = HybridSearchEngine(sem, kw)
        for mode, total in [(kw, 2), (sem, 2), (hybrid, 3)]:
            every = await mode.search(SearchQuery("Harbor", limit=10))
            assert every.total == total
            pages = [await mode.search(SearchQuery("Harbor", limit=1, offset=i)) for i in range(total+1)]
            assert pages[-1] == [] and pages[-1].total == total
            assert [p[0].chunk_id for p in pages[:-1]] == [p.chunk_id for p in every]
            assert {p.doc_id for p in every} <= {"report", "unindexed"}
        assert every.warning
        filters = SearchFilters(tags=["review"], file_types=[".TXT"], project_ids=["a"],
                                entity_ids=["person"], entity_types=["PERSON"], date_range=DateRangeFilter(
                                    start=datetime(2019, 1, 1), end=datetime(2021, 1, 1)))
        hits = await sem.search(SearchQuery("Harbor", filters=filters, sort_by=SortBy.DATE,
                                            sort_order=SortOrder.ASC))
        assert {p.page_number for p in hits} == {1, 2}
        assert all(p.created_at.year == 2020 and p.title == "Interview" for p in hits)
        assert not hits.warning
        embed.embedding_manager.get_model_info.return_value.name = "different-model"
        incompatible = await sem.search(SearchQuery("Harbor", filters=filters))
        assert incompatible.total == 0 and incompatible.warning
        embed.embedding_manager.get_model_info.return_value.name = "fixture"
        assert not await kw.search(SearchQuery("Harbor", filters=SearchFilters(project_ids=["b"])))
        assert not await sem.search(SearchQuery("Harbor", filters=SearchFilters(tags=["other"])))
        assert not await sem.find_similar("report")
        embed.embedding_manager.embed_text.return_value = []
        fallback = await hybrid.search(SearchQuery("Harbor"))
        assert fallback.total == 2 and fallback.warning
        with pytest.raises(FileNotFoundError):
            await parser.parse_document("other-org")

        from arkham_shard_search import api as search_api
        from arkham_shard_search.shard import SearchShard
        search_shard = SearchShard()
        search_shard.frame, search_shard._db = frame, db
        await search_shard._create_schema(db)
        monkeypatch.setattr(search_api, "get_shard", lambda _: search_shard)
        for i in range(2):
            cursor.execute("""
                INSERT INTO arkham_search.pattern_extractions
                    (id, document_id, preset_id, preset_name, category, match_text, chunk_id,
                     context, start_offset, end_offset, page_number, line_number)
                VALUES (%s,'report','port','Port','location','Harbor',%s,'Ada Harbor.',4,10,1,1)
            """, (str(i), chunks[0].id))
        assert (await search_api.get_pattern_extractions(None)).total == 1
        assert (await search_api.get_extraction_stats(None)).total_extractions == 1

        # Failed retries can retain old passages and vectors. Those old
        # records and chunkless documents must never appear as current hits.
        cursor.execute("""
            INSERT INTO arkham_frame.documents(id, filename, tenant_id, project_id, status)
            VALUES ('empty', 'empty.txt', %s, 'a', 'processed')
        """, (str(owner),))
        cursor.execute("UPDATE arkham_frame.documents SET status='failed' WHERE id<>'unindexed' AND id<>'empty'")
        from arkham_shard_search.engines.regex import RegexSearchEngine
        from arkham_shard_search.models import RegexSearchQuery
        rx = RegexSearchEngine(db, frame=frame)
        for status in ("failed", "processing"):
            cursor.execute("UPDATE arkham_frame.documents SET status=%s WHERE id='report'", (status,))
            assert (await search_api.get_pattern_extractions(None)).total == 0
            fallback = await hybrid.search(SearchQuery("Harbor"))
            assert "keyword" in fallback.warning and "2 documents" in fallback.warning
            assert [hit.doc_id for hit in fallback] == ["unindexed"]
            embed.embedding_manager.embed_text.return_value = emb
            dense = await sem.search(SearchQuery("Lake"))
            assert dense.total == 0 and "2 documents" in dense.warning
            assert "compatible embeddings" in dense.warning
            embed.embedding_manager.embed_text.return_value = []
            assert not await kw.search(SearchQuery("Lake"))
            regex = await rx.search(RegexSearchQuery("Harbor"))
            assert not regex.error and "2 documents" in regex.warning
            assert [match.document_id for match in regex.matches] == ["unindexed"]
            scoped = await rx.search(RegexSearchQuery("Lake", document_ids=["unindexed"]))
            assert not scoped.error and not scoped.warning
        cursor.execute("DELETE FROM arkham_frame.documents WHERE id='empty'")

        await documents.index_document(frame, "report", {1: "Ada Coast."})
        assert not (await kw.search(SearchQuery("Coast"))).warning
        assert (await search_api.get_pattern_extractions(None)).total == 0
        cursor.execute("SELECT 1 FROM arkham_vectors.embeddings WHERE id=%s", (chunks[0].vector_id,))
        assert cursor.fetchone() is None
        assert (await kw.search(SearchQuery("Coast")))[0].doc_id == "report"

        # A scan without sentence punctuation still needs searchable passages
        # near the end. Source positions refer to this page, not the document.
        scan = "Ada  \n" + ("recorded words\tand more words\n" * 111) + "tailmarker"
        await documents.index_document(frame, "report", {2: scan})
        pages = {p.page_number: p.text for p in await documents.get_document_pages("report")}
        assert pages[2] == scan
        indexed = await documents.get_document_chunks("report")
        assert len(indexed) > 2 and [c.chunk_index for c in indexed] == list(range(len(indexed)))
        for chunk in indexed:
            assert chunk.text == pages[chunk.page_number][chunk.start_char:chunk.end_char]
            assert 0 < len(chunk.text) <= 500 and chunk.vector_id
        assert indexed[-1].start_char > 2500 and indexed[-1].end_char == len(scan)
        found = await kw.search(SearchQuery("tailmarker"))
        assert found.total == 1
        assert found[0].chunk_id == indexed[-1].id and found[0].page_number == 2
        assert found[0].excerpt == indexed[-1].text and found[0].excerpt.endswith("tailmarker")
        # Check actual inputs to the encoder. Fixed vectors cannot establish
        # whether a model ranks the query as semantically similar.
        assert embed.embedding_manager.embed_batch.call_args.args[0][-1] == found[0].excerpt

        store = VectorStore(vectors)
        name = "test_adapter"
        assert await store.create_collection(name, 384)
        assert name in await store.list_collections()
        point_id = await store.upsert_vector(name, emb, {"tag": "one"})
        assert (await store.search(name, emb, filters={"tag": "one"}))[0]["id"] == point_id
        assert await store.delete_by_filter(name, {"tag": "one"})
        assert not await store.search(name, emb, filters={"tag": "one"})
        assert await store.delete_collection(name)
    finally:
        set_current_tenant_id(before)
        await vectors.shutdown()
        await db.shutdown()
