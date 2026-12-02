"""The application must never decode files locally after a worker failure."""
from io import BytesIO
import socket
import struct
import time

import pytest

from arkham_frame import file_worker
from arkham_frame.file_results import Extraction
from arkham_shard_ingest.intake import IntakeManager, ValidationError
from arkham_shard_ocr import tesseract
from arkham_shard_ocr.shard import OCRShard


@pytest.fixture
def required(monkeypatch, tmp_path):
    monkeypatch.setenv("ARKHAM_FILE_WORKER", "required")
    monkeypatch.setattr(file_worker, "SOCKET", tmp_path / "absent.sock")


@pytest.mark.asyncio
async def test_missing_decoder_does_not_fall_back(required, tmp_path, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("Attempted to use a decoder in the application process")

    monkeypatch.setattr("arkham_shard_ingest.intake.get_current_tenant_id", lambda: "a" * 32)
    intake = IntakeManager(tmp_path, min_file_size=1)
    monkeypatch.setattr(intake.file_classifier, "_detect_mime", unexpected)
    monkeypatch.setattr(tesseract.Image, "open", unexpected)
    with pytest.raises(ValidationError, match="file-worker"):
        await intake.receive_file(BytesIO(b"sample"), "sample.png")
    assert not list(intake.temp_path.iterdir())
    with pytest.raises(file_worker.WorkerError, match="file-worker"):
        tesseract.recognize(BytesIO(b"sample"))


def test_replies_cannot_choose_paths_or_record_identity():
    for extra in ({"file_path": "other"}, {"document_metadata": {"ingest_job_id": "other"}}):
        with pytest.raises(ValueError):
            Extraction.model_validate({"text": "text", "pages": 1, **extra})


def test_result_size_checked_before_read():
    writer, reader = socket.socketpair()
    with reader, writer:
        writer.sendall(struct.pack("!I", file_worker.RESULT_LIMIT + 1))
        with pytest.raises(ValueError, match="message size"):
            file_worker._json_in(reader, file_worker.RESULT_LIMIT, time.monotonic() + 1)


@pytest.mark.asyncio
async def test_ocr_preserves_selectable_text(required, monkeypatch):
    def process(op, path, **options):
        assert op == "ocr-pdf"
        assert options == {"language": "en", "count": 2, "scans": [1]}
        return {"pages": [{"page": 1, "text": "placeholder"}, {"page": 2, "text": "Recognized"}]}

    monkeypatch.setattr(file_worker, "process_file", process)
    result = await OCRShard().ocr_pdf_file(
        "scan.pdf", "doc", "tesseract", "en", native_pages=["Selectable", ""]
    )
    assert result["total_text"] == "Selectable\n\nRecognized"
