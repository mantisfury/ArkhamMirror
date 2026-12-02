"""Read verified originals for hidden-content and forensic scans."""
from dataclasses import dataclass, field
from pathlib import Path
import re
from tempfile import NamedTemporaryFile, TemporaryDirectory

from fastapi import HTTPException

from .middleware.tenant import get_current_tenant_id
from .services.storage import StorageError


@dataclass(frozen=True)
class ScanInput:
    doc_id: str
    extension: str
    mime_type: str
    data: bytes = field(repr=False)

    def scan(self, analyzer, **options):
        # Some parsers reopen the file. Keep the private copy in the scanning
        # thread so request cancellation cannot remove it mid-scan.
        with TemporaryDirectory() as directory:
            with NamedTemporaryFile(dir=directory, suffix=self.extension, delete=False) as file:
                file.write(self.data)
            return analyzer.full_scan(
                doc_id=self.doc_id, file_path=file.name, file_data=self.data,
                mime_type=self.mime_type, **options,
            )


async def read_scan_input(db, storage, doc_id: str) -> ScanInput:
    tenant = get_current_tenant_id()
    if tenant is None:
        raise HTTPException(403, "Organization required")
    if db is None or storage is None:
        raise HTTPException(503, "Document storage unavailable")
    doc = await db.fetch_one(
        """SELECT storage_id, filename, mime_type FROM arkham_frame.documents
           WHERE id=:doc AND tenant_id=:tenant""",
        {"doc": doc_id, "tenant": tenant},
    )
    if not doc:
        raise HTTPException(404, "Document not found")
    if not doc["storage_id"] or not doc["storage_id"].startswith("documents:"):
        raise HTTPException(404, "Document original unavailable")
    try:
        data, metadata = await storage.retrieve(doc["storage_id"])
    except (StorageError, OSError):
        raise HTTPException(404, "Document original unavailable") from None
    if not metadata or metadata.get("document_id") != doc_id:
        raise HTTPException(404, "Document original unavailable")
    suffix = Path(doc["filename"]).suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,16}", suffix):
        suffix = ""
    return ScanInput(doc_id, suffix, doc["mime_type"] or "", data)
