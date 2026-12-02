"""New intake copies belong to an organization. Old jobs keep their saved paths."""
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from arkham_shard_ingest import intake
from arkham_shard_ingest.shard import IngestShard


@pytest.mark.asyncio
async def test_intake_scopes_new_copies_and_duplicates_to_canonical_owner(tmp_path, monkeypatch):
    manager = intake.IntakeManager(tmp_path / "documents")
    classify = Mock(wraps=manager.file_classifier.classify)
    monkeypatch.setattr(manager.file_classifier, "classify", classify)
    payload = b"Synthetic evidence. " * 8
    first, second = uuid4(), uuid4()
    for owner in (first, second):
        monkeypatch.setattr(intake, "get_current_tenant_id", lambda: owner.hex.upper())
        job = await manager.receive_file(BytesIO(payload), "case.txt")
        canonical = str(owner)
        assert job.tenant_id == canonical
        assert classify.call_args.args[0].name == f"{canonical}_{job.id}.txt"
        assert job.file_info.original_name == "case.txt"
        path = job.file_info.path
        assert path.relative_to(manager.storage_path).parts[0] == canonical
        assert path.name == f"{job.id}.txt"
        assert path.read_bytes() == payload
        monkeypatch.setattr(intake, "get_current_tenant_id", lambda: owner)
        duplicate = await manager.receive_file(BytesIO(payload), "renamed.txt")
        assert duplicate is job
    assert len(manager.get_pending_jobs()) == 2
    assert not list(manager.temp_path.iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", [None, "invalid"])
async def test_intake_requires_owner_before_reading_file(tmp_path, monkeypatch, owner):
    monkeypatch.setattr(intake, "get_current_tenant_id", lambda: owner)
    manager = intake.IntakeManager(tmp_path / "documents")
    source = Mock()
    with pytest.raises(intake.ValidationError, match="valid organization"):
        await manager.receive_file(source, "case.txt")
    source.read.assert_not_called()
    assert not list(manager.temp_path.iterdir())
    assert not manager.get_pending_jobs()


@pytest.mark.asyncio
async def test_restored_legacy_job_dispatches_with_original_path(tmp_path):
    manager = intake.IntakeManager(tmp_path / "documents")
    relative = Path("documents/2025/01/01/document/old.txt")
    path = tmp_path / relative
    path.parent.mkdir(parents=True)
    path.write_bytes(b"synthetic legacy evidence")
    job = IngestShard()._row_to_job({
        "id": "old", "filename": "case.txt", "original_path": str(path),
        "tenant_id": uuid4(), "worker_route": ["cpu-extract"], "status": "pending",
        "file_category": "document",
    })
    manager._jobs[job.id] = job
    worker = AsyncMock()
    assert await intake.JobDispatcher(worker, manager).dispatch(job)
    assert worker.enqueue.await_args.kwargs["payload"]["file_path"] == str(relative)
    assert job.file_info.path == path
    assert path.read_bytes() == b"synthetic legacy evidence"
