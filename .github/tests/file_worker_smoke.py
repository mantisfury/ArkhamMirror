"""Exercise media decoding across the installed image's isolation boundary."""
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PIL import Image

from arkham_frame.file_worker import required, WorkerError
from arkham_shard_anomalies.hidden_content import HiddenContentDetector
from arkham_shard_ingest.classifiers.file_type import FileTypeClassifier
from arkham_shard_media_forensics.services.ela_analyzer import ELAAnalyzer
from arkham_shard_media_forensics.services.exif_extractor import ExifExtractor
from arkham_shard_media_forensics.services.perceptual_hash import PerceptualHashService
from arkham_shard_provenance.forensics import MetadataForensicAnalyzer


async def check_media(path):
    assert required()
    # Image synthesis in the harness is fine. Decoding belongs in the worker.
    Image.new("RGB", (96, 128), (120, 140, 170)).save(path)
    with patch.object(Image, "open", side_effect=AssertionError("Unexpected in-app decode")) as decoder:
        classifier = FileTypeClassifier()
        details = classifier.classify(path)
        assert (details.width, details.height) == (96, 128)
        assert (await ExifExtractor(None).extract_all(path))["basic"]
        assert (await ELAAnalyzer(None).analyze(path))["success"]
        hashes = await PerceptualHashService(None).compute_all_hashes(path)
        assert len(hashes["sha256"]) == 64
        assert MetadataForensicAnalyzer().extract_exif(str(path)).width == 96
        assert HiddenContentDetector().analyze_histogram(str(path)) is not None
        with patch("arkham_frame.file_worker.SOCKET", path.parent / "absent.sock"):
            try:
                classifier.classify(path)
            except WorkerError:
                pass
            else:
                raise AssertionError("A missing worker did not stop classification")
        decoder.assert_not_called()


async def check_documents(directory):
    from docx import Document
    from openpyxl import Workbook
    from arkham_shard_ingest.workers.extract_worker import ExtractWorker

    doc = Document()
    doc.add_paragraph("Office receipt")
    doc.save(directory / "memo.docx")
    workbook = Workbook()
    workbook.active.append(["Office receipt"])
    workbook.save(directory / "rows.xlsx")
    (directory / "items.csv").write_text("subject,amount\nOffice receipt,123\n")
    (directory / "mail.eml").write_text("Subject: Office receipt\n\nDelivery summary\n")

    worker = ExtractWorker()
    for name in ("memo.docx", "rows.xlsx", "items.csv", "mail.eml"):
        result = await worker.process_job("fixture", {"file_path": str(directory / name)})
        assert result["success"] and "Office receipt" in result["text"], name


with TemporaryDirectory() as temp:
    asyncio.run(check_media(Path(temp) / "sample.png"))
    asyncio.run(check_documents(Path(temp)))
print("Isolated image, Office, CSV, email and missing-worker checks passed.")
