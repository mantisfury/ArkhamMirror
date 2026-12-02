import gzip
import io
import zipfile

import pytest

from arkham_frame.file_limits import SizeLimitExceeded
from arkham_shard_ingest.intake import IntakeManager
from arkham_shard_ingest.workers.archive_worker import ArchiveWorker


@pytest.mark.asyncio
async def test_receive_enforces_limit_before_writing_and_removes_partial_file(tmp_path, monkeypatch):
    monkeypatch.setattr("arkham_shard_ingest.intake.get_current_tenant_id", lambda: "a" * 32)
    manager = IntakeManager(tmp_path, min_file_size=0)
    manager.max_file_size = 65537
    with pytest.raises(SizeLimitExceeded):
        await manager.receive_file(io.BytesIO(b"a" * 65538), "sample.txt")
    assert not list(manager.temp_path.iterdir())
    assert not manager._jobs
    job = await manager.receive_file(io.BytesIO(b"a" * 65537), "sample.txt")
    assert job.file_info.path.stat().st_size == 65537


def test_expansion_budget_accepts_boundary_and_cleans_partial_results(tmp_path):
    worker = object.__new__(ArchiveWorker)
    worker.MAX_UNCOMPRESSED_SIZE = 32
    archive = tmp_path / "small.gz"
    archive.write_bytes(gzip.compress(b"b" * 32))
    output = tmp_path / "out"
    paths, size = worker._extract(archive, output, None, False)
    assert size == 32 and paths[0].read_bytes() == b"b" * 32
    archive.write_bytes(gzip.compress(b"b" * 33))
    with pytest.raises(SizeLimitExceeded):
        worker._extract(archive, tmp_path / "other", None, False)
    assert not list((tmp_path / "other").iterdir())
    bundle = tmp_path / "two.zip"
    with zipfile.ZipFile(bundle, "w") as z:
        z.writestr("one.txt", b"one")
        z.writestr("two.txt", b"two")
    original = output / "two.txt"
    original.write_text("existing")
    with pytest.raises(FileExistsError):
        worker._extract(bundle, output, None, False)
    assert original.read_text() == "existing"
    assert not (output / "one.txt").exists()
