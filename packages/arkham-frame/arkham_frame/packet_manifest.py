"""Packet imports recreate references only. Never extract an archive member."""
from io import BytesIO
import json
from zipfile import ZipFile

from pydantic import BaseModel, Field

MAX_BUNDLE = 32 * 1024 * 1024
MAX_MANIFEST = 4 * 1024 * 1024


class PacketHeader(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=65536)
    created_by: str = Field(default="import", max_length=255)
    metadata: dict = Field(default_factory=dict)


class Reference(BaseModel):
    content_type: str = Field(max_length=60)
    content_id: str = Field(min_length=1, max_length=255)
    content_title: str | None = Field(default=None, max_length=4096)
    order: int = Field(default=0, ge=0, le=2_147_483_647)


class Manifest(BaseModel):
    packet: PacketHeader
    contents: list[Reference] = Field(max_length=5000)


def checked_manifest(raw: dict) -> dict:
    # Validate the worker's answer in the app as well. Ignore exported file
    # names and data, since references are resolved against local ownership.
    clean = Manifest.model_validate(raw, strict=True).model_dump()
    encoded = json.dumps(clean, ensure_ascii=False, allow_nan=False).encode()
    if len(encoded) > MAX_MANIFEST or b"\\u0000" in encoded:
        raise ValueError("Packet manifest is too large or contains invalid text")
    return clean


def read_manifest(data: bytes) -> dict:
    if len(data) > MAX_BUNDLE:
        raise ValueError("Packet bundle exceeds 32 MiB")
    if data.startswith(b"PK"):
        with ZipFile(BytesIO(data)) as archive:
            if archive.namelist().count("manifest.json") != 1:
                raise ValueError("Expected one packet manifest")
            entry = archive.getinfo("manifest.json")
            if entry.file_size > MAX_MANIFEST:
                raise ValueError("Packet manifest exceeds 4 MiB")
            with archive.open(entry) as stream:
                data = stream.read(MAX_MANIFEST + 1)
            if len(data) > MAX_MANIFEST:
                raise ValueError("Packet manifest exceeds 4 MiB")
    return checked_manifest(json.loads(data))
