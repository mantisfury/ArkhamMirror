from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4
import os

import pytest

from arkham_frame.middleware.tenant import get_current_tenant_id, set_current_tenant_id
from arkham_frame.services.database import DatabaseService
from arkham_frame.services.documents import DocumentError, DocumentService
from arkham_shard_search.engines.regex import RegexSearchEngine
from arkham_shard_search.models import RegexSearchQuery


@pytest.mark.asyncio
async def test_owned_document_and_search_deadline_against_postgres():
    url = os.environ.get("ARKHAM_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Disposable PostgreSQL database required")
    db = DatabaseService(SimpleNamespace(database_url=url))
    await db.initialize()
    documents = DocumentService(db=db)
    owner, other = uuid4(), uuid4()
    previous = get_current_tenant_id()
    document = None
    try:
        await documents.initialize()
        # Schema initialization must also upgrade an existing installation.
        await documents.initialize()
        set_current_tenant_id(None)
        with pytest.raises(DocumentError):
            await documents.create_document("missing-owner.txt", b"case")
        set_current_tenant_id(owner)
        with pytest.raises(DocumentError):
            await documents.create_document("wrong-owner.txt", b"case", tenant_id=other)
        document = await documents.create_document("fixture.txt", b"case")
        saved = await db.fetch_one("SELECT tenant_id FROM arkham_frame.documents WHERE id = :id", {"id": document.id})
        assert str(saved["tenant_id"]) == str(owner)

        read = await db.fetch_all_with_timeout("SELECT current_setting('statement_timeout') AS value", {}, 1234)
        assert read[0]["value"] == "1234ms"
        default = await db.fetch_one("SELECT current_setting('statement_timeout') AS value")
        assert default["value"] != "1234ms"

        await db.execute(
            "INSERT INTO arkham_frame.chunks (id, document_id, chunk_index, text, page_number) "
            "VALUES (:id, :doc, 0, :text, 1)",
            {"id": str(uuid4()), "doc": document.id, "text": "sample literal text"},
        )
        result = await RegexSearchEngine(db).search(RegexSearchQuery("literal", document_ids=[document.id]))
        assert result.error is None
        assert [(m.document_id, m.match_text) for m in result.matches] == [(document.id, "literal")]
        set_current_tenant_id(other)
        result = await RegexSearchEngine(db).search(RegexSearchQuery("literal", document_ids=[document.id]))
        assert result.error is None and not result.matches and result.documents_searched == 0
    finally:
        set_current_tenant_id(previous)
        if document:
            await db.execute("DELETE FROM arkham_frame.chunks WHERE document_id = :id", {"id": document.id})
            await db.execute("DELETE FROM arkham_frame.documents WHERE id = :id", {"id": document.id})
        await db.shutdown()
