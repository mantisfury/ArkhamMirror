"""Exercise the OCR routes and ownership query with synthetic evidence."""
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from arkham_frame.middleware.tenant import get_current_tenant_id, set_current_tenant_id
from arkham_shard_ocr import api, tesseract
from arkham_shard_ocr.shard import OCRShard


@pytest.fixture
def evidence(tmp_path, monkeypatch):
    owner, other = uuid4(), uuid4()

    async def local_owner():
        previous = get_current_tenant_id()
        set_current_tenant_id(owner)
        try:
            yield
        finally:
            set_current_tenant_id(previous)

    def image_at(path):
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("L", (8, 8)).save(path)
        return path.resolve()

    owned_media = image_at(tmp_path / "media_forensics" / str(owner) / "scan.png")
    other_media = image_at(tmp_path / "media_forensics" / str(other) / "scan.png")
    sources = {key: image_at(tmp_path / "documents" / f"{key}.png") for key in ("owned", "other")}
    # These helpers intentionally return either organization's data. Only the
    # shard's real SQL predicate decides which document may reach them.
    documents = SimpleNamespace(
        get_document_pages=AsyncMock(return_value=[]),
        get_document=AsyncMock(side_effect=lambda key: SimpleNamespace(storage_id=key)),
        index_document=AsyncMock(),
    )
    storage = SimpleNamespace(
        base_path=tmp_path,
        get_file_info=AsyncMock(side_effect=lambda key: SimpleNamespace(
            path=sources[key], mime_type="image/png",
        )),
    )
    events = SimpleNamespace(emit=AsyncMock())
    decode = Mock(return_value={"text": "synthetic evidence", "engine": "tesseract"})
    monkeypatch.setattr(tesseract, "recognize", decode)

    # TestClient executes the request on its own thread.
    with closing(sqlite3.connect(":memory:", check_same_thread=False)) as db:
        db.execute("ATTACH ':memory:' AS arkham_frame")
        db.execute("CREATE TABLE arkham_frame.documents (id TEXT PRIMARY KEY, tenant_id TEXT)")
        db.executemany(
            "INSERT INTO arkham_frame.documents VALUES (?, ?)",
            [("owned", str(owner)), ("other", str(other))],
        )

        async def fetch_one(sql, params):
            return db.execute(sql, params).fetchone()

        shard = OCRShard()
        shard._frame = SimpleNamespace(get_service={
            "database": SimpleNamespace(fetch_one=fetch_one),
            "documents": documents, "storage": storage, "events": events,
        }.get)
        monkeypatch.setattr(api, "_shard", shard)
        app = FastAPI()
        app.include_router(api.router, dependencies=[Depends(local_owner)])
        with TestClient(app) as client:
            yield SimpleNamespace(
                client=client, owned_media=owned_media, other_media=other_media,
                sources=sources, documents=documents, storage=storage, events=events,
                decode=decode, frame=shard._frame,
            )


@pytest.mark.parametrize("absolute", [True, False], ids=["absolute", "relative"])
def test_page_accepts_owner_media(evidence, absolute):
    path = str(evidence.owned_media) if absolute else "scan.png"
    response = evidence.client.post("/api/ocr/page", json={"image_path": path})
    assert response.status_code == 200
    assert response.json()["text"] == "synthetic evidence"
    evidence.decode.assert_called_once_with(str(evidence.owned_media), "en")


@pytest.mark.parametrize("kind", ["media", "document"])
def test_page_refuses_other_organization_files(evidence, kind):
    path = evidence.other_media if kind == "media" else evidence.sources["other"]
    response = evidence.client.post("/api/ocr/page", json={"image_path": str(path)})
    assert response.status_code == 404
    assert response.json() == {"detail": "Image file unavailable"}
    evidence.decode.assert_not_called()


@pytest.mark.parametrize("stored_page", [True, False], ids=["page-image", "original-file"])
def test_document_accepts_owner_evidence(evidence, stored_page):
    path = evidence.sources["owned"]
    if stored_page:
        evidence.documents.get_document_pages.return_value = [
            SimpleNamespace(page_number=1, image_path=path)
        ]
    response = evidence.client.post("/api/ocr/document", json={"document_id": "owned"})
    assert response.status_code == 200
    assert response.json()["text"] == "synthetic evidence"
    evidence.decode.assert_called_once_with(str(path), "en")
    evidence.documents.index_document.assert_awaited_once_with(
        evidence.frame, "owned", {1: "synthetic evidence"},
    )


@pytest.mark.parametrize("document_id", ["other", "missing"])
def test_document_unavailable_before_evidence_lookup(evidence, document_id):
    response = evidence.client.post("/api/ocr/document", json={"document_id": document_id})
    assert response.status_code == 404
    assert response.json() == {"detail": "Document unavailable"}
    evidence.documents.get_document_pages.assert_not_called()
    evidence.documents.get_document.assert_not_called()
    evidence.storage.get_file_info.assert_not_called()
    evidence.decode.assert_not_called()
    evidence.documents.index_document.assert_not_called()
    evidence.events.emit.assert_not_called()
