"""Full and quick scans must use the same verified original."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from arkham_frame.middleware.tenant import get_current_tenant_id, set_current_tenant_id
from arkham_frame.services.database import DatabaseService
from arkham_frame.services.documents import DocumentService


@pytest.mark.asyncio
async def test_scan_originals(worker_database_url, tmp_path, monkeypatch):
    from arkham_shard_anomalies import api as anomalies
    from arkham_shard_provenance import api as provenance
    from arkham_shard_provenance.models import MetadataForensicScan

    db = DatabaseService(SimpleNamespace(database_url=worker_database_url))
    storage = Mock(retrieve=AsyncMock(return_value=(b"verified", {"document_id": "report"})))
    stored = AsyncMock()
    detector = Mock()
    analyzer = Mock()
    shard = SimpleNamespace(
        _db=db, hidden_detector=detector, forensic_analyzer=analyzer,
        _store_hidden_content_scan=stored, _store_forensic_scan=stored,
    )
    monkeypatch.setattr(anomalies, "_db", db)
    for api in (anomalies, provenance):
        monkeypatch.setattr(api, "get_shard", lambda request: shard)
        monkeypatch.setattr(api, "_storage", storage)
        monkeypatch.setattr(api, "_event_bus", None)

    external = tmp_path / "other.docx"
    external.write_bytes(b"unrelated")
    paths = []

    def scan(doc_id, file_data, file_path, mime_type, **options):
        path = Path(file_path)
        paths.append(path)
        assert path != external and path.suffix == ".docx"
        assert path.read_bytes() == file_data == b"verified"
        if options:
            return anomalies.HiddenContentScan("s", doc_id, anomalies.HiddenContentScanType.STEGO)
        return MetadataForensicScan("s", doc_id)

    detector.full_scan.side_effect = analyzer.full_scan.side_effect = scan
    detector.quick_scan.return_value = {"doc_id": "report"}
    full_scans = (
        (anomalies.scan_hidden_content, anomalies.HiddenContentScanRequest),
        (provenance.scan_forensics, provenance.ForensicScanRequest),
    )
    owner = uuid4()
    before = get_current_tenant_id()
    try:
        await db.initialize()
        await DocumentService(db).initialize()
        set_current_tenant_id(owner)
        for doc, tenant, key in (
            ("report", owner, "documents:1"), ("foreign", uuid4(), "documents:2"),
            ("legacy", None, "documents:3"), ("path-only", owner, None),
            ("mismatch", owner, "documents:1"),
        ):
            await db.execute("""
                INSERT INTO arkham_frame.documents (id,tenant_id,storage_id,filename,metadata)
                VALUES (:doc,:tenant,:key,'report.docx',jsonb_build_object('storage_path',:path))
            """, {"doc": doc, "tenant": tenant, "key": key, "path": str(external)})

        denied = ["foreign", "legacy", "path-only", "mismatch"]
        for full, request in full_scans:
            for doc in denied:
                with pytest.raises(HTTPException) as error:
                    await full(None, request(doc_id=doc))
                assert error.value.status_code == 404
            assert (await full(None, request(doc_id="report"))).scan["doc_id"] == "report"
        quick = await anomalies.quick_scan_hidden_content(
            None, anomalies.HiddenContentQuickScanRequest(doc_ids=denied + ["report"])
        )
        assert [r["doc_id"] for r in quick["results"] if "error" in r] == denied
        detector.quick_scan.assert_called_once_with("report", b"verified")
        assert len(paths) == 2 and all(not path.exists() for path in paths)
        assert [call.args for call in storage.retrieve.await_args_list] == [("documents:1",)] * 6
        storage.retrieve.side_effect = FileNotFoundError()
        for tenant, status in ((owner, 404), (None, 403)):
            set_current_tenant_id(tenant)
            for full, request in full_scans:
                with pytest.raises(HTTPException) as error:
                    await full(None, request(doc_id="report"))
                assert error.value.status_code == status
        assert stored.await_count == 2
    finally:
        set_current_tenant_id(before)
        await db.shutdown()
