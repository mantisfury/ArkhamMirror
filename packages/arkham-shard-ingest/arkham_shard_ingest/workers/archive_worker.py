"""
ArchiveWorker - Archive extraction and manipulation.

Handles extraction, listing, and creation of various archive formats including
ZIP, TAR, GZIP, BZ2, 7z, and RAR. Part of the cpu-archive worker pool for
file archive operations.
"""

import asyncio
from contextlib import closing, contextmanager
import gzip
import lzma
from arkham_frame.file_limits import copy_limited
import bz2
import logging
import os
import tarfile
import zipfile
from pathlib import Path
from typing import Dict, Any, List, Optional

from arkham_frame.workers.base import BaseWorker

logger = logging.getLogger(__name__)


class _ArchiveReadBudget:
    """Bound the decompressed tar stream, including skipped entries and headers."""
    def __init__(self, source, limit):
        self.source = source
        self.remaining = limit

    def read(self, size):
        limit = self.remaining + 1
        block = self.source.read(limit if size < 0 else min(size, limit))
        self.remaining -= len(block)
        if self.remaining < 0:
            raise ValueError("Archive exceeds its expansion budget")
        return block


class ArchiveWorker(BaseWorker):
    """
    Worker for archive file operations.

    Reads ZIP, TAR (including compressed variants), GZIP, BZ2 and optional RAR.
    The optional 7z backend supports archive creation only.

    Security features:
    - Path traversal prevention
    - Zip bomb detection
    - File size and count limits

    Uses the cpu-archive pool for archive processing tasks.
    """

    pool = "cpu-archive"
    name = "ArchiveWorker"

    # Configuration
    poll_interval = 1.0
    heartbeat_interval = 10.0
    idle_timeout = 300.0  # 5 minutes
    job_timeout = 300.0   # 5 minutes for large archives
    max_retries = 2

    # Security limits
    MAX_FILES = 10000  # Max files in archive
    MAX_UNCOMPRESSED_SIZE = 512 * 1024 * 1024  # Total expanded bytes per operation
    MAX_COMPRESSION_RATIO = 1000  # Detect zip bombs

    def __init__(self, *args, **kwargs):
        """Initialize worker and check for optional dependencies."""
        super().__init__(*args, **kwargs)
        self._check_dependencies()

    def _resolve_path(self, file_path: str) -> Path:
        """
        Resolve file path using DATA_SILO_PATH for Docker/portable deployments.

        Args:
            file_path: Path from payload (may be relative or absolute)

        Returns:
            Resolved absolute Path
        """
        if not os.path.isabs(file_path):
            data_silo = os.environ.get("DATA_SILO_PATH", ".")
            return Path(data_silo) / file_path
        return Path(file_path)

    def _check_dependencies(self):
        """Check which archive libraries are available."""
        self._has_py7zr = False
        self._has_rarfile = False

        try:
            import py7zr
            self._has_py7zr = True
            logger.info("py7zr available for 7z archive creation")
        except ImportError:
            logger.warning("py7zr not installed - 7z extraction unavailable")

        try:
            import rarfile
            self._has_rarfile = True
            logger.info("rarfile available - RAR format supported")
        except ImportError:
            logger.warning("rarfile not installed - RAR extraction unavailable")

    async def process_job(self, job_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        Process an archive operation.

        Payload:
            operation: str - Operation type (extract, extract_file, list, info, create, test)
            archive_path: str - Path to archive file (for most operations)
            output_dir: str - Output directory (for extract operations)
            output_path: str - Output file path (for extract_file, create)
            file_name: str - Specific file to extract (for extract_file)
            files: List[str] - Files to archive (for create)
            format: str - Archive format (for create)
            password: str - Archive password (optional)
            flatten: bool - Flatten directory structure on extract (default: False)
            compression: str - Compression method (for create, default: "deflate")

        Returns:
            dict with operation-specific results and success status

        Raises:
            ValueError: If required parameters are missing or invalid
            FileNotFoundError: If file doesn't exist
            Exception: For other processing errors
        """
        from arkham_frame.file_worker import required

        if required():
            raise ValueError("Archives are disabled. Submit individual files.")
        operation = payload.get("operation")

        if not operation:
            raise ValueError("Missing required parameter: operation")

        # Dispatch to appropriate handler
        if operation == "extract":
            return await self._extract_archive(payload, job_id)
        elif operation == "extract_file":
            return await self._extract_single_file(payload, job_id)
        elif operation == "list":
            return await self._list_archive(payload, job_id)
        elif operation == "info":
            return await self._get_archive_info(payload, job_id)
        elif operation == "create":
            return await self._create_archive(payload, job_id)
        elif operation == "test":
            return await self._test_archive(payload, job_id)
        else:
            raise ValueError(
                f"Unknown operation: {operation}. "
                "Supported: extract, extract_file, list, info, create, test"
            )

    def _detect_format(self, path: Path) -> str:
        """
        Detect archive format from extension and magic bytes.

        Args:
            path: Path to archive file

        Returns:
            Format string (zip, tar, tar.gz, tar.bz2, tar.xz, gz, bz2, 7z, rar)

        Raises:
            ValueError: If format cannot be detected
        """
        ext = path.suffix.lower()

        # Check double extensions first
        full_ext = "".join(path.suffixes[-2:]).lower() if len(path.suffixes) >= 2 else ""

        ext_map = {
            ".tar.gz": "tar.gz",
            ".tgz": "tar.gz",
            ".tar.bz2": "tar.bz2",
            ".tbz2": "tar.bz2",
            ".tar.xz": "tar.xz",
            ".txz": "tar.xz",
        }

        if full_ext in ext_map:
            return ext_map[full_ext]

        # Single extension
        ext_map_single = {
            ".zip": "zip",
            ".tar": "tar",
            ".gz": "gz",
            ".bz2": "bz2",
            ".7z": "7z",
            ".rar": "rar",
        }

        if ext in ext_map_single:
            return ext_map_single[ext]

        # Try magic bytes
        try:
            with open(path, "rb") as f:
                magic = f.read(8)

                # ZIP magic: PK\x03\x04
                if magic.startswith(b"PK\x03\x04"):
                    return "zip"
                # GZIP magic: \x1f\x8b
                elif magic.startswith(b"\x1f\x8b"):
                    return "gz"
                # BZ2 magic: BZ
                elif magic.startswith(b"BZ"):
                    return "bz2"
                # 7z magic: 7z\xBC\xAF\x27\x1C
                elif magic.startswith(b"7z\xBC\xAF\x27\x1C"):
                    return "7z"
                # RAR magic: Rar!\x1A\x07
                elif magic.startswith(b"Rar!\x1A\x07"):
                    return "rar"
                # TAR (ustar format): check at offset 257
                f.seek(257)
                tar_magic = f.read(5)
                if tar_magic == b"ustar":
                    return "tar"
        except Exception as e:
            logger.warning(f"Could not read magic bytes: {e}")

        raise ValueError(
            f"Could not detect archive format for {path.name}. "
            "Supported extensions: .zip, .tar, .tar.gz, .tgz, .tar.bz2, .tbz2, "
            ".tar.xz, .gz, .bz2, .7z, .rar"
        )

    def _sanitize_path(self, base_dir: Path, archive_path: str) -> Path:
        """
        Sanitize extracted file path to prevent directory traversal.

        Args:
            base_dir: Base directory for extraction
            archive_path: Path from archive member

        Returns:
            Sanitized absolute path

        Raises:
            ValueError: If path attempts directory traversal
        """
        # Remove leading slashes and backslashes
        clean_path = archive_path.lstrip("/\\")

        # Resolve path components
        parts = Path(clean_path).parts

        # Check for directory traversal
        for part in parts:
            if part == "..":
                raise ValueError(
                    f"Path traversal detected in archive member: {archive_path}"
                )

        # Build final path
        final_path = base_dir / clean_path

        # Ensure it's actually within base_dir
        try:
            final_path.resolve().relative_to(base_dir.resolve())
        except ValueError:
            raise ValueError(
                f"Archive member escapes output directory: {archive_path}"
            )

        return final_path

    def _expanded_limit(self, archive_path: Path) -> int:
        return min(self.MAX_UNCOMPRESSED_SIZE, archive_path.stat().st_size * self.MAX_COMPRESSION_RATIO)

    @contextmanager
    def _tar_members(self, path: Path, format_type: str):
        opener = {"tar": open, "tar.gz": gzip.open, "tar.bz2": bz2.open, "tar.xz": lzma.open}[format_type]
        limit = self._expanded_limit(path)
        with opener(path, "rb") as raw:
            with tarfile.open(fileobj=_ArchiveReadBudget(raw, limit), mode="r|") as archive:
                def members():
                    for number, member in enumerate(archive, 1):
                        if number > self.MAX_FILES or member.size > limit:
                            raise ValueError("Archive exceeds its entry or expansion budget")
                        yield archive, member
                yield members()

    def _members(self, archive_path: Path, format_type: str, password):
        """Yield one regular member at a time while its input stream is open."""
        if format_type in ("zip", "rar"):
            if format_type == "zip":
                container = zipfile.ZipFile(archive_path)
                if password:
                    container.setpassword(password.encode("utf-8"))
            else:
                if not self._has_rarfile:
                    raise ImportError("RAR support is unavailable")
                import rarfile
                container = rarfile.RarFile(archive_path)
                if password:
                    container.setpassword(password)
            with container:
                members = container.infolist()
                if len(members) > self.MAX_FILES:
                    raise ValueError("Archive contains too many entries")
                if sum(m.file_size for m in members) > self._expanded_limit(archive_path):
                    raise ValueError("Archive exceeds its expansion budget")
                for member in members:
                    directory = member.is_dir() if format_type == "zip" else member.isdir()
                    if not directory:
                        with container.open(member) as source:
                            yield member.filename, source
        elif format_type.startswith("tar"):
            with self._tar_members(archive_path, format_type) as members:
                for archive, member in members:
                    if member.isfile():
                        with archive.extractfile(member) as source:
                            yield member.name, source
        elif format_type in ("gz", "bz2"):
            opener = gzip.open if format_type == "gz" else bz2.open
            with opener(archive_path, "rb") as source:
                yield archive_path.stem, source
        else:
            # The optional 7z reader materializes solid blocks before returning
            # the first file. Until that decoder is isolated it cannot honor the budget.
            raise ValueError(f"Bounded extraction is unavailable for {format_type}")

    def _extract(self, archive_path, output_dir, password, flatten, selected=None, output_path=None):
        format_type = self._detect_format(archive_path)
        limit = self._expanded_limit(archive_path)
        output_dir.mkdir(parents=True, exist_ok=True)
        created = []
        total = 0
        try:
            for name, source in self._members(archive_path, format_type, password):
                if selected is not None and name != selected:
                    continue
                if selected is None:
                    dest = self._sanitize_path(output_dir, Path(name).name if flatten else name)
                else:
                    dest = output_path
                dest.parent.mkdir(parents=True, exist_ok=True)
                # Never overwrite evidence or follow a destination symlink.
                with dest.open("xb") as target:
                    created.append(dest)
                    total += copy_limited(source, target, limit - total)
                if selected is not None:
                    break
            if selected is not None and not created:
                raise FileNotFoundError("Archive member not found")
        except BaseException:
            for dest in created:
                dest.unlink(missing_ok=True)
            raise
        return created, total

    async def _extract_archive(self, payload: Dict[str, Any], job_id: str) -> Dict[str, Any]:
        if not payload.get("archive_path") or not payload.get("output_dir"):
            raise ValueError("An archive and output directory are required")
        path = self._resolve_path(payload["archive_path"])
        directory = self._resolve_path(payload["output_dir"])
        files, size = await asyncio.to_thread(
            self._extract, path, directory, payload.get("password"), payload.get("flatten", False)
        )
        return {"files": [str(p) for p in files], "count": len(files), "total_size": size, "success": True}

    async def _extract_single_file(self, payload: Dict[str, Any], job_id: str) -> Dict[str, Any]:
        if not all(payload.get(key) for key in ("archive_path", "file_name", "output_path")):
            raise ValueError("An archive, member name and output file are required")
        src = self._resolve_path(payload["archive_path"])
        dest = self._resolve_path(payload["output_path"])
        _, size = await asyncio.to_thread(
            self._extract, src, dest.parent, payload.get("password"), False, payload["file_name"], dest
        )
        return {"path": str(dest), "size": size, "success": True}

    async def _list_archive(self, payload: Dict[str, Any], job_id: str) -> Dict[str, Any]:
        """
        List contents of archive without extracting.

        Payload:
            archive_path: str - Path to archive

        Returns:
            dict with files list (name, size, compressed, is_dir), count
        """
        archive_path = payload.get("archive_path")

        if not archive_path:
            raise ValueError("Missing required parameter: archive_path")

        # Resolve relative path using DATA_SILO_PATH
        archive_path = self._resolve_path(archive_path)

        if not archive_path.exists():
            raise FileNotFoundError(f"Archive not found: {archive_path}")

        format_type = self._detect_format(archive_path)
        logger.info(f"Listing {format_type} archive: {archive_path.name} (job {job_id})")

        # Run listing in executor
        def list_files():
            files = []

            if format_type == "zip":
                with zipfile.ZipFile(archive_path, "r") as zf:
                    if len(zf.infolist()) > self.MAX_FILES:
                        raise ValueError("Archive contains too many entries")
                    for info in zf.infolist():
                        files.append({
                            "name": info.filename,
                            "size": info.file_size,
                            "compressed": info.compress_size,
                            "is_dir": info.is_dir(),
                        })

            elif format_type.startswith("tar"):
                with self._tar_members(archive_path, format_type) as members:
                    for _, member in members:
                        files.append({
                            "name": member.name,
                            "size": member.size,
                            "compressed": 0,  # TAR doesn't track per-file compression
                            "is_dir": member.isdir(),
                        })

            elif format_type == "gz":
                # Single file
                files.append({
                    "name": archive_path.stem,
                    "size": 0,  # Unknown without decompression
                    "compressed": archive_path.stat().st_size,
                    "is_dir": False,
                })

            elif format_type == "bz2":
                # Single file
                files.append({
                    "name": archive_path.stem,
                    "size": 0,  # Unknown without decompression
                    "compressed": archive_path.stat().st_size,
                    "is_dir": False,
                })

            elif format_type == "7z":
                raise ValueError("Bounded archive inspection is unavailable for 7z")

            elif format_type == "rar":
                if not self._has_rarfile:
                    raise ImportError("rarfile not installed")

                import rarfile

                with rarfile.RarFile(archive_path, "r") as rf:
                    if len(rf.infolist()) > self.MAX_FILES:
                        raise ValueError("Archive contains too many entries")
                    for info in rf.infolist():
                        files.append({
                            "name": info.filename,
                            "size": info.file_size,
                            "compressed": info.compress_size,
                            "is_dir": info.isdir(),
                        })

            else:
                raise ValueError(f"Listing not supported for: {format_type}")

            return files

        loop = asyncio.get_event_loop()
        files = await loop.run_in_executor(None, list_files)

        logger.info(f"Archive contains {len(files)} items")

        return {
            "files": files,
            "count": len(files),
        }

    async def _get_archive_info(self, payload: Dict[str, Any], job_id: str) -> Dict[str, Any]:
        """
        Get archive metadata.

        Payload:
            archive_path: str - Path to archive

        Returns:
            dict with format, file_count, total_size, compressed_size, is_encrypted
        """
        archive_path = payload.get("archive_path")

        if not archive_path:
            raise ValueError("Missing required parameter: archive_path")

        # Resolve relative path using DATA_SILO_PATH
        archive_path = self._resolve_path(archive_path)

        if not archive_path.exists():
            raise FileNotFoundError(f"Archive not found: {archive_path}")

        format_type = self._detect_format(archive_path)
        logger.info(f"Getting info for {format_type} archive: {archive_path.name} (job {job_id})")

        # Run info gathering in executor
        def get_info():
            file_count = 0
            total_size = 0
            compressed_size = archive_path.stat().st_size
            is_encrypted = False

            if format_type == "zip":
                with zipfile.ZipFile(archive_path, "r") as zf:
                    if len(zf.infolist()) > self.MAX_FILES:
                        raise ValueError("Archive contains too many entries")
                    for info in zf.infolist():
                        if not info.is_dir():
                            file_count += 1
                            total_size += info.file_size
                        # Check for encryption
                        if info.flag_bits & 0x1:
                            is_encrypted = True

            elif format_type.startswith("tar"):
                with self._tar_members(archive_path, format_type) as members:
                    for _, member in members:
                        if member.isfile():
                            file_count += 1
                            total_size += member.size

            elif format_type in ["gz", "bz2"]:
                file_count = 1
                # Size unknown without decompression

            elif format_type == "7z":
                raise ValueError("Bounded archive inspection is unavailable for 7z")

            elif format_type == "rar":
                if not self._has_rarfile:
                    raise ImportError("rarfile not installed")

                import rarfile

                with rarfile.RarFile(archive_path, "r") as rf:
                    if len(rf.infolist()) > self.MAX_FILES:
                        raise ValueError("Archive contains too many entries")
                    for info in rf.infolist():
                        if not info.isdir():
                            file_count += 1
                            total_size += info.file_size
                    # Check if any file is encrypted
                    is_encrypted = any(i.needs_password() for i in rf.infolist())

            else:
                raise ValueError(f"Info not supported for: {format_type}")

            return file_count, total_size, compressed_size, is_encrypted

        loop = asyncio.get_event_loop()
        count, size, comp_size, encrypted = await loop.run_in_executor(None, get_info)

        return {
            "format": format_type,
            "file_count": count,
            "total_size": size,
            "compressed_size": comp_size,
            "is_encrypted": encrypted,
        }

    async def _create_archive(self, payload: Dict[str, Any], job_id: str) -> Dict[str, Any]:
        """
        Create a new archive from files.

        Payload:
            output_path: str - Output archive path
            files: List[str] - Files to include
            format: str - Archive format (zip, tar, tar.gz, tar.bz2, tar.xz)
            compression: str - Compression method (default: "deflate" for ZIP)

        Returns:
            dict with path, size, file_count, success
        """
        output_path = payload.get("output_path")
        files = payload.get("files", [])
        format_type = payload.get("format", "zip").lower()
        compression = payload.get("compression", "deflate")

        if not output_path:
            raise ValueError("Missing required parameter: output_path")
        if not files:
            raise ValueError("Missing required parameter: files (must be non-empty list)")

        # Resolve relative paths using DATA_SILO_PATH
        output_path = self._resolve_path(output_path)
        file_paths = [self._resolve_path(f) for f in files]

        # Validate all files exist
        for fp in file_paths:
            if not fp.exists():
                raise FileNotFoundError(f"File not found: {fp}")

        logger.info(
            f"Creating {format_type} archive with {len(files)} files: "
            f"{output_path.name} (job {job_id})"
        )

        # Create parent directory
        output_path.parent.mkdir(parents=True, exist_ok=True)

        # Run creation in executor
        def create():
            file_count = 0

            if format_type == "zip":
                compress_map = {
                    "deflate": zipfile.ZIP_DEFLATED,
                    "stored": zipfile.ZIP_STORED,
                    "bzip2": zipfile.ZIP_BZIP2,
                    "lzma": zipfile.ZIP_LZMA,
                }
                compress_type = compress_map.get(compression, zipfile.ZIP_DEFLATED)

                with zipfile.ZipFile(output_path, "w", compression=compress_type) as zf:
                    for fp in file_paths:
                        if fp.is_file():
                            zf.write(fp, arcname=fp.name)
                            file_count += 1

            elif format_type.startswith("tar"):
                mode = "w"
                if format_type == "tar.gz":
                    mode = "w:gz"
                elif format_type == "tar.bz2":
                    mode = "w:bz2"
                elif format_type == "tar.xz":
                    mode = "w:xz"

                with tarfile.open(output_path, mode) as tf:
                    for fp in file_paths:
                        if fp.is_file():
                            tf.add(fp, arcname=fp.name)
                            file_count += 1

            elif format_type == "7z":
                if not self._has_py7zr:
                    raise ImportError("py7zr not installed")

                import py7zr

                with py7zr.SevenZipFile(output_path, mode="w") as archive:
                    for fp in file_paths:
                        if fp.is_file():
                            archive.write(fp, arcname=fp.name)
                            file_count += 1

            else:
                raise ValueError(
                    f"Unsupported format for creation: {format_type}. "
                    "Supported: zip, tar, tar.gz, tar.bz2, tar.xz, 7z"
                )

            return file_count

        loop = asyncio.get_event_loop()
        count = await loop.run_in_executor(None, create)

        final_size = output_path.stat().st_size

        logger.info(
            f"Created archive with {count} files ({final_size / (1024**2):.1f}MB)"
        )

        return {
            "path": str(output_path),
            "size": final_size,
            "file_count": count,
            "success": True,
        }

    async def _test_archive(self, payload: Dict[str, Any], job_id: str) -> Dict[str, Any]:
        """
        Test archive integrity.

        Payload:
            archive_path: str - Path to archive

        Returns:
            dict with valid (bool), errors (list), success
        """
        archive_path = payload.get("archive_path")

        if not archive_path:
            raise ValueError("Missing required parameter: archive_path")

        # Resolve relative path using DATA_SILO_PATH
        archive_path = self._resolve_path(archive_path)

        if not archive_path.exists():
            raise FileNotFoundError(f"Archive not found: {archive_path}")

        format_type = self._detect_format(archive_path)
        logger.info(f"Testing {format_type} archive: {archive_path.name} (job {job_id})")

        # Run test in executor
        def test():
            limit = self._expanded_limit(archive_path)
            try:
                with open(os.devnull, "wb") as sink:
                    with closing(self._members(archive_path, format_type, payload.get("password"))) as members:
                        for _, source in members:
                            limit -= copy_limited(source, sink, limit)
                return True, []
            except (ValueError, OSError, tarfile.TarError, zipfile.BadZipFile) as exc:
                return False, [str(exc)]

        loop = asyncio.get_event_loop()
        is_valid, error_list = await loop.run_in_executor(None, test)

        logger.info(f"Archive test: {'PASSED' if is_valid else 'FAILED'}")

        return {
            "valid": is_valid,
            "errors": error_list,
            "success": True,
        }


if __name__ == "__main__":
    """Run the worker if executed directly."""
    from arkham_frame.workers.base import run_worker

    run_worker(ArchiveWorker)
