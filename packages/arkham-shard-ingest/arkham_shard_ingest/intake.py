"""File intake and job management."""

import asyncio
import hashlib
import logging
import os
import shutil
import uuid
from datetime import datetime
from pathlib import Path
from typing import BinaryIO

import aiofiles
from arkham_frame.file_worker import required
from arkham_frame.file_limits import open_raster, CHUNK_SIZE, SizeLimitExceeded
from arkham_frame.middleware.tenant import get_current_tenant_id

from .classifiers import FileTypeClassifier, ImageQualityClassifier
from .models import (
    FileCategory,
    FileInfo,
    ImageQuality,
    IngestBatch,
    IngestJob,
    JobPriority,
    JobStatus,
)

logger = logging.getLogger(__name__)


class ValidationError(Exception):
    """Raised when file validation fails."""
    pass


class IntakeManager:
    """
    Manages file intake, classification, and job creation.

    Uses an in-memory cache for performance while persisting changes to
    the database through the shard's persistence methods. When a job/batch
    is requested, it's first checked in the cache. If not found, it can be
    loaded from the database.
    """

    # Validation defaults
    MAX_BATCH_FILES = 100
    DEFAULT_MIN_SIZE_BYTES = 100  # Files smaller than this are likely corrupt
    DEFAULT_MAX_SIZE_MB = 100  # 100MB default limit

    def __init__(
        self,
        storage_path: Path,
        temp_path: Path | None = None,
        ocr_mode: str = "auto",
        min_file_size: int | None = None,
        max_file_size_mb: int | None = None,
        enable_validation: bool = True,
        enable_deduplication: bool = True,
        enable_downscale: bool = True,
        skip_blank_pages: bool = True,
        data_silo_path: Path | None = None,
        shard=None,
    ):
        self.storage_path = Path(storage_path)
        self.temp_path = Path(temp_path) if temp_path else self.storage_path / "temp"
        # Store base path for creating portable relative paths
        # This allows workers in different environments (Docker vs host) to resolve paths
        self.data_silo_path = Path(data_silo_path).resolve() if data_silo_path else self.storage_path.parent.resolve()
        self.ocr_mode = ocr_mode
        self.enable_validation = enable_validation
        self.enable_deduplication = enable_deduplication
        self.enable_downscale = enable_downscale
        self.skip_blank_pages = skip_blank_pages
        self.min_file_size = min_file_size if min_file_size is not None else self.DEFAULT_MIN_SIZE_BYTES
        self.max_file_size = (max_file_size_mb if max_file_size_mb is not None else self.DEFAULT_MAX_SIZE_MB) * 1024 * 1024

        # Shard reference for database persistence
        self._shard = shard

        # Ensure directories exist
        self.storage_path.mkdir(parents=True, exist_ok=True)
        self.temp_path.mkdir(parents=True, exist_ok=True)

        # Classifiers
        self.file_classifier = FileTypeClassifier()
        self.image_classifier = ImageQualityClassifier()

        # Active jobs and batches (in-memory cache)
        self._jobs: dict[str, IngestJob] = {}
        self._batches: dict[str, IngestBatch] = {}

        # Deduplication: checksum -> job_id (loaded from DB on startup)
        self._checksums: dict[tuple[str | None, str | None, str], str] = {}

    def set_shard(self, shard) -> None:
        """Set the shard reference for database persistence."""
        self._shard = shard
        logger.debug("IntakeManager: shard reference set for persistence")

    async def initialize_from_db(self) -> None:
        """Load checksums from database for deduplication on startup."""
        if self._shard:
            self._checksums = await self._shard._load_checksums()
            logger.info(f"Loaded {len(self._checksums)} checksums from database")

    def get_relative_path(self, absolute_path: Path) -> str:
        """
        Convert an absolute path to a path relative to data_silo_path.

        This ensures portability across different environments (Docker, host, etc.)
        """
        try:
            return str(absolute_path.resolve().relative_to(self.data_silo_path))
        except ValueError:
            # Path is not under data_silo_path, return as-is
            logger.warning(f"Path {absolute_path} is not under {self.data_silo_path}")
            return str(absolute_path)

    def upload_destination(self) -> str:
        """Snapshot this request's validated case, including explicit Global."""
        if not self._shard or not get_current_tenant_id():
            return "global"
        return self._shard._frame.active_project_id or "global"

    async def receive_file(
        self,
        file: BinaryIO,
        filename: str,
        priority: JobPriority = JobPriority.USER,
        ocr_mode: str | None = None,
        *, destination: str | None = None,
    ) -> IngestJob:
        """
        Receive an uploaded file and create an ingest job.

        Args:
            file: File-like object with the content
            filename: Original filename
            priority: Job priority level
            ocr_mode: OCR routing mode override (auto, paddle_only, qwen_only).
                      If None, uses the instance default.

        Returns:
            Created IngestJob
        """
        # Snapshot the organization before reading bytes or looking up duplicates.
        try:
            owner = str(uuid.UUID(str(get_current_tenant_id())))
        except ValueError as exc:
            raise ValidationError("File intake requires a valid organization") from exc
        destination = destination if destination is not None else self.upload_destination()
        project_id = None if destination == "global" else str(destination)

        # Use request-level ocr_mode if provided, otherwise fall back to instance default
        effective_ocr_mode = ocr_mode if ocr_mode else self.ocr_mode
        # Generate unique ID
        job_id = str(uuid.uuid4())

        # Save to temp location
        suffix = Path(self._sanitize_filename(filename)).suffix
        temp_file = self.temp_path / f"{owner}_{job_id}{suffix}"

        # Calculate checksum while saving
        checksum = hashlib.sha256()
        size = 0
        try:
            async with aiofiles.open(temp_file, "xb") as f:
                while chunk := file.read(min(CHUNK_SIZE, self.max_file_size - size + 1)):
                    size += len(chunk)
                    if size > self.max_file_size:
                        raise SizeLimitExceeded("File exceeds the configured ingestion limit")
                    await f.write(chunk)
                    checksum.update(chunk)
        except BaseException:
            temp_file.unlink(missing_ok=True)
            raise

        file_hash = checksum.hexdigest()
        cache_key = (owner, project_id, file_hash)

        # Deduplication check: if we've seen this file before, return existing job
        if self.enable_deduplication:
            # Check cache first
            existing_job_id = self._checksums.get(cache_key)

            # If not in cache, check database
            if not existing_job_id and self._shard:
                existing_job_id = await self._shard._check_duplicate(file_hash, project_id)
                if existing_job_id:
                    self._checksums[cache_key] = existing_job_id  # Cache it

            if existing_job_id:
                existing_job = self._jobs.get(existing_job_id)
                # If not in cache, load from database
                if not existing_job and self._shard:
                    existing_job = await self._shard._load_job(existing_job_id)
                    if existing_job:
                        self._jobs[existing_job_id] = existing_job  # Cache it

                if (existing_job and existing_job.status in (JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.DEAD)
                        and self._shard and owner
                        and not await self._shard._has_document(existing_job.id, project_id)):
                    existing_job = None

                if (existing_job and existing_job.tenant_id == owner
                        and existing_job.project_id == project_id
                        and (existing_job.status not in (JobStatus.FAILED, JobStatus.DEAD)
                             or (existing_job.result or {}).get("retry_index"))):
                    # Clean up temp file and return existing job
                    temp_file.unlink(missing_ok=True)
                    logger.info(
                        f"Duplicate detected: {filename} matches existing job {existing_job_id}"
                    )
                    return existing_job

        # Get extension for validation
        extension = Path(filename).suffix.lower()

        # Early validation: reject corrupt/invalid files before processing
        try:
            self._validate_file(temp_file, extension)
            if required():
                try:
                    file_info = await asyncio.to_thread(self.file_classifier.classify, temp_file)
                except ValueError as exc:
                    raise ValidationError(str(exc)) from exc
                if file_info.category == FileCategory.ARCHIVE:
                    raise ValidationError("Archives are disabled. Submit individual files.")
                if file_info.category == FileCategory.IMAGE and effective_ocr_mode == "qwen_only":
                    raise ValidationError("Docker image intake supports local Tesseract OCR only")
            else:
                file_info = self.file_classifier.classify(temp_file)
        except ValidationError as e:
            temp_file.unlink(missing_ok=True)
            logger.warning(f"Validation failed for {filename}: {e}")
            raise
        except BaseException:
            temp_file.unlink(missing_ok=True)
            raise

        file_info.original_name = filename
        file_info.checksum = file_hash

        # Create job with route
        route = self._determine_route(file_info)

        job = IngestJob(
            id=job_id,
            file_info=file_info,
            priority=priority,
            tenant_id=owner,
            project_id=project_id,
            worker_route=route,
        )

        # Quality classification for images
        if file_info.category == FileCategory.IMAGE and required():
            # The OCR queue uses isolated Tesseract. No native image quality
            # classifier, resizer or cloud escalation in the app container.
            job.worker_route = ["gpu-paddle"]
        elif file_info.category == FileCategory.IMAGE:
            job.quality_score = self.image_classifier.classify(temp_file)
            if effective_ocr_mode == "auto" and not os.environ.get("VLM_ENDPOINT"):
                effective_ocr_mode = "paddle_only"
            # Update route based on quality
            job.worker_route = self.image_classifier.get_ocr_route(
                job.quality_score,
                ocr_mode=effective_ocr_mode,
                enable_downscale=self.enable_downscale,
                skip_blank_pages=self.skip_blank_pages,
            ) or ["gpu-paddle"]  # A nearly blank image can still contain evidence.

        # Move to permanent storage
        try:
            permanent_path = self._get_storage_path(owner, job_id, file_info.category, file_info.extension)
            permanent_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(temp_file, permanent_path)
        except BaseException:
            temp_file.unlink(missing_ok=True)
            raise
        job.file_info.path = permanent_path

        # Never acknowledge an upload that failed to reach the durable job store.
        if self._shard:
            await self._shard._save_job(job)
        self._jobs[job_id] = job
        self._checksums[cache_key] = job_id

        logger.info(
            f"Received file: {filename} -> job {job_id} "
            f"(category={file_info.category.value}, route={route})"
        )

        return job

    async def receive_batch(
        self,
        files: list[tuple[BinaryIO, str]],
        priority: JobPriority = JobPriority.BATCH,
        ocr_mode: str | None = None,
        *, destination: str | None = None,
    ) -> IngestBatch:
        """
        Receive multiple files as a batch.

        Args:
            files: List of (file, filename) tuples
            priority: Priority for all jobs in batch
            ocr_mode: OCR routing mode override for all files in batch

        Returns:
            Created IngestBatch
        """
        batch_id = str(uuid.uuid4())
        batch = IngestBatch(
            id=batch_id,
            priority=priority,
            total_files=len(files),
        )

        destination = destination if destination is not None else self.upload_destination()
        for file, filename in files:
            try:
                job = await self.receive_file(
                    file, filename, priority, ocr_mode=ocr_mode, destination=destination,
                )
                batch.jobs.append(job)
                batch.failed += int(job.status in (JobStatus.FAILED, JobStatus.DEAD))
                batch.completed += int(job.status == JobStatus.COMPLETED)
            except Exception as e:
                logger.error(f"Failed to receive {filename}: {e}")
                batch.failed += 1

        self._batches[batch_id] = batch

        # Persist to database
        if self._shard:
            try:
                await self._shard._save_batch(batch)
            except Exception as e:
                logger.error(f"Failed to persist batch {batch_id} to database: {e}")

        return batch

    async def receive_path(
        self,
        path: Path,
        priority: JobPriority = JobPriority.BATCH,
        recursive: bool = True,
        ocr_mode: str | None = None,
    ) -> IngestBatch:
        """
        Ingest files from a local path.

        Args:
            path: File or directory path
            priority: Job priority
            recursive: If directory, recurse into subdirectories
            ocr_mode: OCR routing mode override

        Returns:
            Created IngestBatch
        """
        path = Path(path)

        if path.is_file():
            # Single file
            with open(path, "rb") as f:
                job = await self.receive_file(f, path.name, priority, ocr_mode=ocr_mode)
            batch = IngestBatch(
                id=str(uuid.uuid4()),
                jobs=[job],
                priority=priority,
                total_files=1,
            )
            self._batches[batch.id] = batch
            return batch

        elif path.is_dir():
            # Directory
            files = []
            pattern = "**/*" if recursive else "*"
            for file_path in path.glob(pattern):
                if file_path.is_file():
                    files.append((open(file_path, "rb"), file_path.name))

            batch = await self.receive_batch(files, priority, ocr_mode=ocr_mode)

            # Close file handles
            for f, _ in files:
                f.close()

            return batch

        else:
            raise FileNotFoundError(f"Path not found: {path}")

    def get_job(self, job_id: str) -> IngestJob | None:
        """Get a job by ID."""
        return self._jobs.get(job_id)

    def get_batch(self, batch_id: str) -> IngestBatch | None:
        """Get a batch by ID."""
        return self._batches.get(batch_id)

    def get_pending_jobs(self, limit: int = 100) -> list[IngestJob]:
        """Get pending jobs, sorted by priority."""
        pending = [j for j in self._jobs.values() if j.status == JobStatus.PENDING]
        # Sort by priority (lower = higher priority)
        pending.sort(key=lambda j: (j.priority.value, j.created_at))
        return pending[:limit]

    async def update_job_status(
        self,
        job_id: str,
        status: JobStatus,
        result: dict | None = None,
        error: str | None = None,
    ) -> None:
        """Update job status."""
        job = self._jobs.get(job_id)
        if not job:
            logger.warning(f"Job not found: {job_id}")
            return

        # Never advertise completion from memory unless the database committed it.
        if self._shard:
            await self._shard._update_job_status(job_id, status, error, result)

        job.status = status
        if status in (JobStatus.COMPLETED, JobStatus.QUEUED):
            job.error = None
        if status == JobStatus.QUEUED:
            job.completed_at = None

        if status == JobStatus.PROCESSING:
            job.started_at = datetime.utcnow()
        elif status in (JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.DEAD):
            job.completed_at = datetime.utcnow()

        if result:
            job.result = result
        if error:
            job.error = error
            job.retry_count += 1

        # Update batch if applicable
        batch_id = None
        for batch in self._batches.values():
            if job in batch.jobs:
                batch_id = batch.id
                batch.completed = sum(j.status == JobStatus.COMPLETED for j in batch.jobs)
                rejected = batch.total_files - len(batch.jobs)
                batch.failed = rejected + sum(j.status in (JobStatus.FAILED, JobStatus.DEAD) for j in batch.jobs)
                batch.completed_at = datetime.utcnow() if batch.is_complete else None

        # Update batch progress in database
        if batch_id and self._shard:
            try:
                await self._shard._update_batch_progress(batch_id)
            except Exception as e:
                logger.error(f"Failed to persist batch progress {batch_id}: {e}")

    def _determine_route(self, file_info: FileInfo) -> list[str]:
        """Determine initial worker route for file."""
        return self.file_classifier.get_route(file_info)

    def team_text_path(self, owner: str, job_id: str) -> Path:
        """Use the same organization layout and an app-selected text extension."""
        return self._get_storage_path(
            str(uuid.UUID(owner)), str(uuid.UUID(job_id)), FileCategory.DOCUMENT, ".txt",
        )

    def _get_storage_path(self, owner: str, job_id: str, category: FileCategory, ext: str) -> Path:
        """Place new copies under the owner. Existing jobs retain their saved paths."""
        date_str = datetime.utcnow().strftime("%Y/%m/%d")

        root = self.storage_path.parent.resolve() / self.storage_path.name
        path = root / owner / date_str / category.value / f"{job_id}{ext}"
        if path.resolve() != path:
            raise ValidationError("Evidence directory is unavailable")
        return path

    def _sanitize_filename(self, filename: str) -> str:
        """Sanitize filename for safe storage."""
        import re
        import unicodedata

        if not filename:
            return "unnamed"

        # Normalize unicode (NFC form)
        safe = unicodedata.normalize('NFC', filename)

        # Replace path separators
        safe = re.sub(r'[/\\]', '_', safe)

        # Block directory traversal patterns
        safe = re.sub(r'\.\.+', '_', safe)

        # Remove control characters (U+0000-U+001F and U+007F-U+009F)
        safe = re.sub(r'[\x00-\x1f\x7f-\x9f]', '', safe)

        # Replace Windows-forbidden characters
        safe = re.sub(r'[<>:"|?*]', '_', safe)

        # Collapse multiple underscores
        safe = re.sub(r'_+', '_', safe)

        # Strip leading/trailing dots, spaces, and underscores
        safe = safe.strip('. \t_')

        # Block Windows reserved names (CON, PRN, AUX, NUL, COM1-9, LPT1-9)
        reserved = {'CON', 'PRN', 'AUX', 'NUL'} | {f'COM{i}' for i in range(1, 10)} | {f'LPT{i}' for i in range(1, 10)}
        name_part = safe.split('.')[0].upper() if '.' in safe else safe.upper()
        if name_part in reserved:
            safe = f"file_{safe}"

        # Limit length while preserving extension
        if len(safe) > 200:
            if '.' in safe:
                name, ext = safe.rsplit('.', 1)
                # Limit extension to 10 chars
                ext = ext[:10]
                safe = f"{name[:200-len(ext)-1]}.{ext}"
            else:
                safe = safe[:200]

        return safe or "unnamed"

    def _validate_file(self, path: Path, extension: str) -> None:
        """
        Validate file before processing.

        Raises:
            ValidationError: If file fails validation
        """
        if not self.enable_validation:
            return

        size = path.stat().st_size

        # Size checks
        if size < self.min_file_size:
            raise ValidationError(
                f"File too small ({size} bytes). Minimum is {self.min_file_size} bytes."
            )
        if size > self.max_file_size:
            max_mb = self.max_file_size / (1024 * 1024)
            raise ValidationError(
                f"File too large ({size / (1024*1024):.1f}MB). Maximum is {max_mb:.0f}MB."
            )

        # Format validation happens with classification in the file worker.
        if required():
            return

        # Format-specific validation
        ext = extension.lower()

        # Validate images can be opened
        if ext in (".png", ".jpg", ".jpeg", ".tiff", ".tif", ".bmp", ".webp"):
            try:
                from PIL import Image
                with open_raster(path) as img:
                    img.verify()  # Verify it's a valid image
            except Exception as e:
                raise ValidationError(f"Invalid image file: {e}")

        # Validate PDFs can be read
        elif ext == ".pdf":
            try:
                from pypdf import PdfReader
                reader = PdfReader(path)
                page_count = len(reader.pages)
                if page_count == 0:
                    raise ValidationError("PDF has no pages")
            except ValidationError:
                raise
            except Exception as e:
                raise ValidationError(f"Invalid PDF file: {e}")


class JobDispatcher:
    """
    Dispatches jobs to worker pools.
    """

    def __init__(self, worker_service, intake_manager: IntakeManager | None = None):
        """
        Args:
            worker_service: Frame's WorkerService instance
            intake_manager: IntakeManager for path resolution (optional for backwards compat)
        """
        self.worker_service = worker_service
        self.intake_manager = intake_manager
        self._active_jobs: dict[str, str] = {}  # job_id -> worker_pool

    async def dispatch(self, job: IngestJob) -> bool:
        """
        Dispatch a job to its first worker pool.

        Returns:
            True if dispatched successfully
        """
        if job.status in (JobStatus.FAILED, JobStatus.DEAD) and (job.result or {}).get("retry_index"):
            # A duplicate upload must not overwrite the saved pages or create a second document.
            return False
        if job.status in (JobStatus.COMPLETED, JobStatus.PROCESSING) or job.id in self._active_jobs:
            return True
        if not job.worker_route:
            job.error = "No processing route is available for this file"
            job.status = JobStatus.FAILED
            if self.intake_manager:
                await self.intake_manager.update_job_status(job.id, job.status, error=job.error)
            return False

        # Get first worker pool (may include operation suffix like "cpu-image:downscale")
        pool_spec = job.worker_route[0]
        job.current_worker = pool_spec
        job.status = JobStatus.QUEUED

        # Parse pool:operation format (e.g., "cpu-image:downscale" -> pool="cpu-image", operation="downscale")
        if ":" in pool_spec:
            pool, operation = pool_spec.split(":", 1)
        else:
            pool = pool_spec
            operation = None

        try:
            # Build payload with portable relative path
            # Workers use DATA_SILO_PATH env var to resolve the full path
            if self.intake_manager:
                file_path = self.intake_manager.get_relative_path(job.file_info.path)
            else:
                # Fallback to absolute path (less portable but backwards compatible)
                file_path = str(job.file_info.path.resolve())

            payload = {
                "file_path": file_path,
                "file_info": {
                    "name": job.file_info.original_name,
                    "mime_type": job.file_info.mime_type,
                    "category": job.file_info.category.value,
                    "size": job.file_info.size_bytes,
                },
                "quality_score": (
                    {
                        "classification": job.quality_score.classification.value,
                        "issues": job.quality_score.issues,
                        "analysis_ms": job.quality_score.analysis_ms,
                    }
                    if job.quality_score
                    else None
                ),
                "route": job.worker_route,
                "route_index": 0,
            }

            # Add operation if specified in pool name
            if job.file_info.category == FileCategory.IMAGE:
                payload["image_path"] = file_path
            if operation:
                payload["operation"] = operation

            if self.intake_manager:
                await self.intake_manager.update_job_status(job.id, JobStatus.QUEUED)
            # Enqueue to worker service
            await self.worker_service.enqueue(
                pool=pool,
                job_id=job.id,
                payload=payload,
                priority=job.priority.value,
            )

            self._active_jobs[job.id] = pool
            logger.info(f"Dispatched job {job.id} to {pool}")
            return True

        except Exception as e:
            logger.error(f"Failed to dispatch job {job.id}: {e}")
            job.status = JobStatus.FAILED
            job.error = str(e)
            if self.intake_manager:
                await self.intake_manager.update_job_status(job.id, job.status, error=job.error)
            return False

    async def advance(self, job: IngestJob, result: dict) -> bool:
        """
        Advance a job to the next worker in its route.

        Called when a worker completes its step.

        Returns:
            True if advanced to next step, False if complete
        """
        # Find current position in route
        try:
            current_idx = job.worker_route.index(job.current_worker)
        except ValueError:
            current_idx = 0

        next_idx = current_idx + 1

        if next_idx >= len(job.worker_route):
            # Registration and text persistence must succeed before completion.
            job.status = JobStatus.PROCESSING
            job.result = result
            self._active_jobs.pop(job.id, None)
            return False

        # Dispatch to next worker (may include operation suffix like "cpu-image:downscale")
        pool_spec = job.worker_route[next_idx]
        job.current_worker = pool_spec

        # Parse pool:operation format
        if ":" in pool_spec:
            pool, operation = pool_spec.split(":", 1)
        else:
            pool = pool_spec
            operation = None

        # Build payload with accumulated results
        payload = {
            **result,  # Pass along accumulated results
            "route": job.worker_route,
            "route_index": next_idx,
        }

        # Add operation if specified in pool name
        if operation:
            payload["operation"] = operation

        await self.worker_service.enqueue(
            pool=pool,
            job_id=job.id,
            payload=payload,
            priority=job.priority.value,
        )

        self._active_jobs[job.id] = pool
        return True

    async def retry(self, job: IngestJob) -> bool:
        """
        Retry a failed job.

        Returns:
            True if retried, False if max retries exceeded
        """
        if not job.can_retry:
            job.status = JobStatus.DEAD
            return False

        job.status = JobStatus.PENDING
        self._active_jobs.pop(job.id, None)
        job.error = None
        return await self.dispatch(job)
