"""Bounded copies and file access within ArkhamMirror-managed storage."""
from pathlib import Path
from typing import BinaryIO

MAX_UPLOAD_BYTES = 100 * 1024 * 1024
CHUNK_SIZE = 64 * 1024


class SizeLimitExceeded(ValueError):
    """The source exceeds the permitted number of bytes."""


def copy_limited(source: BinaryIO, destination: BinaryIO, limit: int) -> int:
    written = 0
    while chunk := source.read(min(CHUNK_SIZE, limit - written + 1)):
        if written + len(chunk) > limit:
            raise SizeLimitExceeded("File exceeds the permitted size")
        destination.write(chunk)
        written += len(chunk)
    return written


def open_raster(source):
    """Open one supported raster and check dimensions before a decoder allocates pixels."""
    from .file_worker import required
    if required():
        raise ValueError("Raster decoding is restricted to the isolated file worker")

    from PIL import Image

    image = Image.open(source, formats=("PNG", "JPEG", "TIFF", "BMP", "WEBP", "GIF", "PPM"))
    if image.width * image.height > 16_000_000:
        image.close()
        raise SizeLimitExceeded("Image exceeds the 16-megapixel limit")
    return image


def evidence_root(frame) -> Path:
    storage = frame.get_service("storage")
    if storage is None or not storage.base_path:
        raise RuntimeError("Evidence storage is unavailable")
    return Path(storage.base_path).resolve(strict=True)


def confined_file(directory: Path, supplied: str | Path) -> Path:
    """Interpret relative paths from the supplied root and require a regular file."""
    try:
        path = (directory / supplied).resolve(strict=True)
        if path.is_relative_to(directory.resolve(strict=True)) and path.is_file():
            return path
    except (OSError, ValueError, RuntimeError):
        pass
    raise FileNotFoundError("Evidence file is unavailable")


def tenant_media_directory(frame, tenant_id) -> Path:
    from uuid import UUID

    root = evidence_root(frame)
    directory = root / "media_forensics" / str(UUID(str(tenant_id)))
    # Reject redirected storage directories as well as links escaping the silo.
    if directory.resolve() != directory:
        raise FileNotFoundError("Evidence directory is unavailable")
    return directory
