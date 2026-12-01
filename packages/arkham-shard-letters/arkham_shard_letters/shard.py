"""
Letters Shard - Main Shard Implementation

Letter generation for ArkhamFrame - creates formal letters from templates
including FOIA requests, complaints, legal correspondence, and custom documents.
"""

import logging
import html
import re
import textwrap
from datetime import datetime
from typing import Any, Dict, List, Optional
from urllib.parse import quote
from uuid import uuid4

from anyio import CapacityLimiter, to_thread

from arkham_frame import ArkhamShard

from .models import (
    ExportFormat,
    Letter,
    LetterExportResult,
    LetterFilter,
    LetterSizeError,
    LetterStatistics,
    LetterStatus,
    LetterTemplate,
    LetterType,
    PlaceholderValue,
)

logger = logging.getLogger(__name__)


_MAX_TEXT_CHARS = 100_000
_MAX_DOCUMENT_LINES = 2_000
_TEXT_FIELDS = (
    "title", "content", "subject", "re_line", "reference_number",
    "sender_name", "sender_address", "sender_email",
    "recipient_name", "recipient_address", "recipient_email",
)


def _text_size(letter: Letter) -> int:
    return sum(len(getattr(letter, field) or "") for field in _TEXT_FIELDS)


def _check_size(size: int, previous: int = 0) -> None:
    # Owners of oversized older letters can shorten their text in stages.
    if size > max(_MAX_TEXT_CHARS, previous):
        raise LetterSizeError(f"Letter text and template text are limited to {_MAX_TEXT_CHARS:,} characters.")


# List/detail queries must not load binary exports or expose legacy host paths.
_LETTER_COLUMNS = """
    id, title, letter_type, status, content, template_id,
    recipient_name, recipient_address, recipient_email,
    sender_name, sender_address, sender_email, subject, reference_number, re_line,
    created_at, updated_at, finalized_at, sent_at, metadata,
    last_export_format, last_exported_at, (last_export_content IS NOT NULL) AS has_export
"""


def _download_url(letter_id: str) -> str:
    return f"/api/letters/{quote(letter_id, safe='')}/download"


class LettersShard(ArkhamShard):
    """
    Letters Shard - Generates formal letters from templates.

    This shard provides:
    - Letter generation from templates with placeholder substitution
    - Multiple letter types (FOIA, complaint, demand, notice, etc.)
    - Template management with reusable content
    - Export to multiple formats (PDF, DOCX, HTML, Markdown, TXT)
    - Draft management and finalization workflow
    - Statistics and analytics
    """

    name = "letters"
    version = "0.1.2"
    description = "Letter generation - create formal letters from templates"

    def __init__(self):
        super().__init__()  # Auto-loads manifest from shard.yaml
        self.frame = None
        self._db = None
        self._events = None
        self._llm = None
        self._storage = None
        self._export_limiter = CapacityLimiter(2)
        self._initialized = False

    async def initialize(self, frame) -> None:
        """Initialize shard with frame services."""
        self.frame = frame
        self._db = frame.database
        self._events = frame.events
        self._llm = getattr(frame, "llm", None)
        self._storage = getattr(frame, "storage", None)

        # Create database schema
        await self._create_schema()

        # Register self in app state for API access
        if hasattr(frame, "app") and frame.app:
            frame.app.state.letters_shard = self

        self._initialized = True
        logger.info(f"LettersShard initialized (v{self.version})")

    async def shutdown(self) -> None:
        """Clean shutdown of shard."""
        self._initialized = False
        logger.info("LettersShard shutdown complete")

    def get_routes(self):
        """Return FastAPI router for this shard."""
        from .api import router
        return router

    # === Database Schema ===

    async def _create_schema(self) -> None:
        """Create database tables for letters shard."""
        if not self._db:
            raise RuntimeError("Letters requires a database")

        # Letters table
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS arkham_letters (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                letter_type TEXT NOT NULL,
                status TEXT DEFAULT 'draft',

                content TEXT DEFAULT '',
                template_id TEXT,

                recipient_name TEXT,
                recipient_address TEXT,
                recipient_email TEXT,
                sender_name TEXT,
                sender_address TEXT,
                sender_email TEXT,

                subject TEXT,
                reference_number TEXT,
                re_line TEXT,

                created_at TEXT,
                updated_at TEXT,
                finalized_at TEXT,
                sent_at TEXT,

                last_export_format TEXT,
                last_export_path TEXT,
                last_exported_at TEXT,

                metadata TEXT DEFAULT '{}'
            )
        """)

        # Templates table
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS arkham_letter_templates (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                letter_type TEXT NOT NULL,
                description TEXT,

                content_template TEXT NOT NULL,
                subject_template TEXT,

                placeholders TEXT DEFAULT '[]',
                required_placeholders TEXT DEFAULT '[]',

                default_sender_name TEXT,
                default_sender_address TEXT,
                default_sender_email TEXT,

                created_at TEXT,
                updated_at TEXT,
                metadata TEXT DEFAULT '{}'
            )
        """)

        # Create indexes
        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_letters_status ON arkham_letters(status)
        """)
        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_letters_type ON arkham_letters(letter_type)
        """)
        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_letters_created ON arkham_letters(created_at)
        """)
        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_letters_template ON arkham_letters(template_id)
        """)
        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_templates_type ON arkham_letter_templates(letter_type)
        """)

        # Existing rows with unknown ownership stay inaccessible.
        await self._db.execute("ALTER TABLE arkham_letters ADD COLUMN IF NOT EXISTS tenant_id UUID")
        await self._db.execute("ALTER TABLE arkham_letter_templates ADD COLUMN IF NOT EXISTS tenant_id UUID")
        await self._db.execute("ALTER TABLE arkham_letters ADD COLUMN IF NOT EXISTS last_export_content BYTEA")

        # Previous versions could copy text from another tenant through either
        # template interface. The link metadata is editable, so it cannot prove
        # where that stored text came from. Preserve uncertain rows for review.
        await self._db.execute("ALTER TABLE arkham_letters ADD COLUMN IF NOT EXISTS content_reviewed BOOLEAN")
        await self._db.execute("""
            UPDATE arkham_letters SET content_reviewed = (
                template_id IS NULL AND COALESCE(metadata, '') !~
                    '"(from_template|from_shared_template|shared_template_id)"[[:space:]]*:'
            ) WHERE content_reviewed IS NULL
        """)

        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_letters_tenant
            ON arkham_letters(tenant_id)
        """)

        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_letter_templates_tenant
            ON arkham_letter_templates(tenant_id)
        """)

        logger.debug("Letters schema created/verified")

    # === Public API Methods - Letters ===

    async def create_letter(
        self,
        title: str,
        letter_type: LetterType,
        content: str = "",
        template_id: Optional[str] = None,
        recipient_name: Optional[str] = None,
        recipient_address: Optional[str] = None,
        subject: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Letter:
        """Create a new letter."""
        if template_id is not None and not await self.get_template(template_id):
            raise LookupError("Letter template not found")
        letter_id = str(uuid4())
        now = datetime.utcnow()

        letter = Letter(
            id=letter_id,
            title=title,
            letter_type=letter_type,
            status=LetterStatus.DRAFT,
            content=content,
            template_id=template_id,
            recipient_name=recipient_name,
            recipient_address=recipient_address,
            subject=subject,
            created_at=now,
            updated_at=now,
            metadata=metadata or {},
        )

        _check_size(_text_size(letter))
        await self._save_letter(letter)

        # Emit event
        if self._events:
            await self._events.emit(
                "letters.letter.created",
                {
                    "letter_id": letter_id,
                    "letter_type": letter_type.value,
                    "title": title,
                    "template_id": template_id,
                },
                source=self.name,
            )

        return letter

    async def get_letter(self, letter_id: str) -> Optional[Letter]:
        """Get a letter by ID."""
        if not self._db:
            return None

        row = await self._db.fetch_one(
            f"SELECT {_LETTER_COLUMNS} FROM arkham_letters WHERE id = ? AND tenant_id = ? AND content_reviewed IS TRUE",
            [letter_id, str(self.get_tenant_id())],
        )
        return self._row_to_letter(row) if row else None

    async def list_letters(
        self,
        filter: Optional[LetterFilter] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> List[Letter]:
        """List letters with optional filtering."""
        if not self._db:
            return []

        query = f"SELECT {_LETTER_COLUMNS} FROM arkham_letters WHERE tenant_id = ? AND content_reviewed IS TRUE"
        params = [str(self.get_tenant_id())]

        if filter:
            if filter.status:
                query += " AND status = ?"
                params.append(filter.status.value)
            if filter.letter_type:
                query += " AND letter_type = ?"
                params.append(filter.letter_type.value)
            if filter.template_id:
                query += " AND template_id = ?"
                params.append(filter.template_id)
            if filter.search_text:
                query += " AND (title LIKE ? OR content LIKE ? OR recipient_name LIKE ?)"
                search = f"%{filter.search_text}%"
                params.extend([search, search, search])

        query += " ORDER BY updated_at DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])

        rows = await self._db.fetch_all(query, params)
        return [self._row_to_letter(row) for row in rows]

    async def update_letter(
        self,
        letter_id: str,
        title: Optional[str] = None,
        content: Optional[str] = None,
        status: Optional[LetterStatus] = None,
        recipient_name: Optional[str] = None,
        recipient_address: Optional[str] = None,
        subject: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Optional[Letter]:
        """Update a letter."""
        letter = await self.get_letter(letter_id)
        if not letter:
            return None

        previous_size = _text_size(letter)

        # Update fields
        if title is not None:
            letter.title = title
        if content is not None:
            letter.content = content
        if status is not None:
            old_status = letter.status
            letter.status = status
            # Track status transitions
            if status == LetterStatus.FINALIZED and old_status != LetterStatus.FINALIZED:
                letter.finalized_at = datetime.utcnow()
            elif status == LetterStatus.SENT and old_status != LetterStatus.SENT:
                letter.sent_at = datetime.utcnow()
        if recipient_name is not None:
            letter.recipient_name = recipient_name
        if recipient_address is not None:
            letter.recipient_address = recipient_address
        if subject is not None:
            letter.subject = subject
        if metadata is not None:
            letter.metadata.update(metadata)

        _check_size(_text_size(letter), previous_size)
        letter.updated_at = datetime.utcnow()

        await self._save_letter(letter, update=True)

        # Emit event
        if self._events:
            event_name = "letters.letter.updated"
            if status == LetterStatus.FINALIZED:
                event_name = "letters.letter.finalized"
            elif status == LetterStatus.SENT:
                event_name = "letters.letter.sent"

            await self._events.emit(
                event_name,
                {
                    "letter_id": letter_id,
                    "status": letter.status.value,
                    "title": letter.title,
                },
                source=self.name,
            )

        return letter

    async def delete_letter(self, letter_id: str) -> bool:
        """Delete a letter."""
        if not self._db:
            return False

        # The snapshot is part of this row. Never follow a persisted filesystem path.
        removed = await self._db.execute_affected(
            "DELETE FROM arkham_letters WHERE id = ? AND tenant_id = ? AND content_reviewed IS TRUE",
            [letter_id, str(self.get_tenant_id())],
        )
        return removed == 1

    async def get_count(self, status: Optional[str] = None) -> int:
        """Get count of letters, optionally filtered by status."""
        if not self._db:
            return 0

        query = "SELECT COUNT(*) as count FROM arkham_letters WHERE tenant_id = ? AND content_reviewed IS TRUE"
        params = [str(self.get_tenant_id())]
        if status:
            query += " AND status = ?"
            params.append(status)
        result = await self._db.fetch_one(query, params)
        return result["count"] if result else 0

    # === Public API Methods - Templates ===

    async def create_template(
        self,
        name: str,
        letter_type: LetterType,
        description: str,
        content_template: str,
        subject_template: Optional[str] = None,
        default_sender_name: Optional[str] = None,
        default_sender_address: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> LetterTemplate:
        """Create a new letter template."""
        template_id = str(uuid4())
        now = datetime.utcnow()

        _check_size(len(content_template) + len(subject_template or ""))
        # Extract placeholders from template
        placeholders = self._extract_placeholders(content_template)
        if subject_template:
            placeholders.update(self._extract_placeholders(subject_template))

        template = LetterTemplate(
            id=template_id,
            name=name,
            letter_type=letter_type,
            description=description,
            content_template=content_template,
            subject_template=subject_template,
            placeholders=list(placeholders),
            required_placeholders=[],  # Would be configured separately
            default_sender_name=default_sender_name,
            default_sender_address=default_sender_address,
            created_at=now,
            updated_at=now,
            metadata=metadata or {},
        )

        await self._save_template(template)

        # Emit event
        if self._events:
            await self._events.emit(
                "letters.template.created",
                {
                    "template_id": template_id,
                    "name": name,
                    "letter_type": letter_type.value,
                    "placeholders": template.placeholders,
                },
                source=self.name,
            )

        return template

    async def get_template(self, template_id: str) -> Optional[LetterTemplate]:
        """Get a template by ID."""
        if not self._db:
            return None

        row = await self._db.fetch_one(
            "SELECT * FROM arkham_letter_templates WHERE id = ? AND tenant_id = ?",
            [template_id, str(self.get_tenant_id())],
        )
        return self._row_to_template(row) if row else None

    async def list_templates(
        self,
        letter_type: Optional[LetterType] = None,
        limit: int = 100,
        offset: int = 0,
    ) -> List[LetterTemplate]:
        """List letter templates."""
        if not self._db:
            return []

        query = "SELECT * FROM arkham_letter_templates WHERE tenant_id = ?"
        params = [str(self.get_tenant_id())]

        if letter_type:
            query += " AND letter_type = ?"
            params.append(letter_type.value)

        query += " ORDER BY name LIMIT ? OFFSET ?"
        params.extend([limit, offset])

        rows = await self._db.fetch_all(query, params)
        return [self._row_to_template(row) for row in rows]

    async def update_template(
        self,
        template_id: str,
        name: Optional[str] = None,
        description: Optional[str] = None,
        content_template: Optional[str] = None,
        subject_template: Optional[str] = None,
    ) -> Optional[LetterTemplate]:
        """Update a template."""
        template = await self.get_template(template_id)
        if not template:
            return None

        previous_size = len(template.content_template) + len(template.subject_template or "")
        updated_content = template.content_template if content_template is None else content_template
        updated_subject = template.subject_template if subject_template is None else subject_template
        _check_size(len(updated_content) + len(updated_subject or ""), previous_size)
        if name is not None:
            template.name = name
        if description is not None:
            template.description = description
        if content_template is not None:
            template.content_template = content_template
            # Re-extract placeholders
            template.placeholders = list(self._extract_placeholders(content_template))
        if subject_template is not None:
            template.subject_template = subject_template

        template.updated_at = datetime.utcnow()

        await self._save_template(template, update=True)

        # Emit event
        if self._events:
            await self._events.emit(
                "letters.template.updated",
                {
                    "template_id": template_id,
                    "name": template.name,
                },
                source=self.name,
            )

        return template

    async def delete_template(self, template_id: str) -> bool:
        """Delete a template."""
        if not self._db:
            return False

        removed = await self._db.execute_affected(
            "DELETE FROM arkham_letter_templates WHERE id = ? AND tenant_id = ?",
            [template_id, str(self.get_tenant_id())],
        )
        return removed == 1

    # === Template Application ===

    async def apply_template(
        self,
        template_id: str,
        title: str,
        placeholder_values: List[PlaceholderValue],
        recipient_name: Optional[str] = None,
        recipient_address: Optional[str] = None,
    ) -> Letter:
        """Create a new letter from a template with placeholder substitution."""
        template = await self.get_template(template_id)
        if not template:
            raise LookupError("Letter template not found")

        # Build placeholder map
        placeholder_map = {pv.key: pv.value for pv in placeholder_values}

        # Render content
        content = self._render_template(template.content_template, placeholder_map)

        # Render subject if template has one
        subject = None
        if template.subject_template:
            subject = self._render_template(template.subject_template, placeholder_map)

        # Create letter with rendered content
        letter = await self.create_letter(
            title=title,
            letter_type=template.letter_type,
            content=content,
            template_id=template_id,
            recipient_name=recipient_name or "",
            recipient_address=recipient_address or "",
            subject=subject,
            metadata={
                "from_template": template_id,
                "template_name": template.name,
                "placeholders_used": list(placeholder_map.keys()),
            },
        )

        # Emit event
        if self._events:
            await self._events.emit(
                "letters.template.applied",
                {
                    "letter_id": letter.id,
                    "template_id": template_id,
                    "template_name": template.name,
                },
                source=self.name,
            )

        return letter

    # === Export Methods ===

    async def export_letter(
        self,
        letter_id: str,
        export_format: ExportFormat,
    ) -> LetterExportResult:
        """Export a letter to a file format."""
        import time
        start_time = time.time()

        letter = await self.get_letter(letter_id)
        if not letter:
            raise LookupError("Letter not found")

        try:
            # Generate export content
            file_content = await self._generate_export(letter, export_format)

            # Persist one tenant-owned snapshot. Saving a new version is atomic, and
            # never rewrites letter content if an edit happens during generation.
            file_path = _download_url(letter.id)
            saved = await self._db.execute_affected(
                """UPDATE arkham_letters
                   SET last_export_content=?, last_export_format=?, last_export_path=NULL,
                       last_exported_at=?
                   WHERE id=? AND tenant_id=? AND content_reviewed IS TRUE""",
                [file_content, export_format.value, datetime.utcnow().isoformat(),
                 letter.id, str(self.get_tenant_id())],
            )

        except LetterSizeError:
            raise
        except Exception:
            logger.exception("Letter export failed")
            return LetterExportResult(
                letter_id=letter_id,
                success=False,
                export_format=export_format,
                errors=["Letter export failed"],
            )

        if saved != 1:
            raise LookupError("Letter not found")
        processing_time = (time.time() - start_time) * 1000

        # Emit event
        if self._events:
            try:
                await self._events.emit(
                    "letters.letter.exported",
                    {
                        "letter_id": letter_id,
                        "export_format": export_format.value,
                        "file_path": file_path,
                    },
                    source=self.name,
                )
            except Exception:
                logger.exception("Failed to deliver letter export event")

        return LetterExportResult(
            letter_id=letter_id,
            success=True,
            export_format=export_format,
            file_path=file_path,
            file_size=len(file_content),
            processing_time_ms=processing_time,
        )

    async def get_export(self, letter_id: str) -> Optional[tuple[ExportFormat, bytes]]:
        """Read the latest safe snapshot, including its format, in a single query."""
        row = await self._db.fetch_one(
            """SELECT last_export_format, last_export_content FROM arkham_letters
               WHERE id=? AND tenant_id=? AND content_reviewed IS TRUE AND last_export_content IS NOT NULL""",
            [letter_id, str(self.get_tenant_id())],
        )
        if row is None:
            return None
        return ExportFormat(row["last_export_format"]), bytes(row["last_export_content"])

    # === Statistics ===

    async def get_statistics(self) -> LetterStatistics:
        """Get statistics about letters in the system."""
        if not self._db:
            return LetterStatistics()

        params = [str(self.get_tenant_id())]

        # Total letters
        total = await self._db.fetch_one(
            "SELECT COUNT(*) as count FROM arkham_letters WHERE tenant_id = ? AND content_reviewed IS TRUE",
            params,
        )
        total_letters = total["count"] if total else 0

        # By status
        status_rows = await self._db.fetch_all(
            "SELECT status, COUNT(*) as count FROM arkham_letters WHERE tenant_id = ? AND content_reviewed IS TRUE GROUP BY status",
            params,
        )
        by_status = {row["status"]: row["count"] for row in status_rows}

        # By type
        type_rows = await self._db.fetch_all(
            "SELECT letter_type, COUNT(*) as count FROM arkham_letters WHERE tenant_id = ? AND content_reviewed IS TRUE GROUP BY letter_type",
            params,
        )
        by_type = {row["letter_type"]: row["count"] for row in type_rows}

        # Templates
        templates = await self._db.fetch_one(
            "SELECT COUNT(*) as count FROM arkham_letter_templates WHERE tenant_id = ?",
            params,
        )
        total_templates = templates["count"] if templates else 0

        # Template types
        template_type_rows = await self._db.fetch_all(
            "SELECT letter_type, COUNT(*) as count FROM arkham_letter_templates WHERE tenant_id = ? GROUP BY letter_type",
            params,
        )
        by_template_type = {row["letter_type"]: row["count"] for row in template_type_rows}

        # Recent letters (stub - would need date filtering)
        letters_last_24h = 0
        letters_last_7d = 0
        letters_last_30d = 0

        # Exports (stub - would track in separate table)
        total_exports = 0
        by_export_format = {}

        return LetterStatistics(
            total_letters=total_letters,
            by_status=by_status,
            by_type=by_type,
            total_templates=total_templates,
            by_template_type=by_template_type,
            letters_last_24h=letters_last_24h,
            letters_last_7d=letters_last_7d,
            letters_last_30d=letters_last_30d,
            total_exports=total_exports,
            by_export_format=by_export_format,
        )

    # === Private Helper Methods ===

    def _extract_placeholders(self, template: str) -> set:
        """Extract placeholder variables from template string."""
        # Find all {{placeholder}} patterns
        pattern = r'\{\{(\w+)\}\}'
        matches = re.findall(pattern, template)
        return set(matches)

    def _render_template(self, template: str, placeholder_map: Dict[str, str]) -> str:
        """Render a template by substituting placeholders."""
        # Values are literal text; do not expand placeholders inside replacements.
        size = len(template)

        def substitute(match):
            nonlocal size
            value = placeholder_map.get(match[1], match[0])
            size += len(value) - len(match[0])
            _check_size(size)
            return value

        _check_size(size)
        return re.sub(r"\{\{(\w+)\}\}", substitute, template)

    async def _generate_export(self, letter: Letter, export_format: ExportFormat) -> bytes:
        """Generate export file content."""
        _check_size(_text_size(letter))
        letter_data = self._build_letter_data(letter)

        # Export based on format
        if export_format == ExportFormat.TXT:
            return self._format_letter_text(letter_data).encode('utf-8')
        elif export_format == ExportFormat.MARKDOWN:
            return self._generate_markdown(letter, letter_data)
        elif export_format == ExportFormat.HTML:
            return self._generate_html(letter, letter_data)
        elif export_format in (ExportFormat.PDF, ExportFormat.DOCX):
            lines = sum(len(letter_data[field].splitlines()) for field in _TEXT_FIELDS)
            if lines > _MAX_DOCUMENT_LINES:
                raise LetterSizeError(f"PDF and DOCX exports are limited to {_MAX_DOCUMENT_LINES:,} lines.")
            render = self._generate_pdf if export_format == ExportFormat.PDF else self._generate_docx
            return await to_thread.run_sync(render, letter, letter_data, limiter=self._export_limiter)
        else:
            return self._format_letter_text(letter_data).encode('utf-8')

    def _build_letter_data(self, letter: Letter) -> Dict[str, Any]:
        """Build structured letter data for rendering."""
        data = {field: getattr(letter, field) or "" for field in _TEXT_FIELDS}
        data["date"] = datetime.utcnow().strftime("%B %d, %Y")
        data["letter_type"] = letter.letter_type.value
        return data

    def _format_letter_text(self, data: Dict[str, Any]) -> str:
        """Format letter as plain text."""
        lines = []

        # Header
        if data["sender_name"]:
            lines.append(data["sender_name"])
        if data["sender_address"]:
            lines.append(data["sender_address"])
        if data["sender_email"]:
            lines.append(data["sender_email"])

        lines.append("")
        lines.append(data["date"])
        lines.append("")

        # Recipient
        if data["recipient_name"]:
            lines.append(data["recipient_name"])
        if data["recipient_address"]:
            lines.append(data["recipient_address"])

        lines.append("")

        # Subject/RE
        if data["subject"]:
            lines.append(f"Subject: {data['subject']}")
        if data["re_line"]:
            lines.append(f"RE: {data['re_line']}")
        if data["reference_number"]:
            lines.append(f"Reference: {data['reference_number']}")

        if data["subject"] or data["re_line"] or data["reference_number"]:
            lines.append("")

        # Salutation
        if data["recipient_name"]:
            lines.append(f"Dear {data['recipient_name']}:")
        else:
            lines.append("Dear Sir/Madam:")

        lines.append("")

        # Body
        lines.append(data["content"])

        lines.append("")

        # Closing
        lines.append("Sincerely,")
        lines.append("")
        if data["sender_name"]:
            lines.append(data["sender_name"])

        return "\n".join(lines)

    def _generate_markdown(self, letter: Letter, data: Dict[str, Any]) -> bytes:
        """Generate Markdown formatted letter."""
        # Entity-encode punctuation so user text cannot introduce Markdown links,
        # embedded resources or raw HTML when a recipient previews the file.
        data = {
            key: re.sub(r"[^\w\s]", lambda match: f"&#{ord(match[0])};", value)
            for key, value in data.items()
        }
        md = f"""# {data['title']}

**Date:** {data['date']}
**Type:** {data['letter_type'].replace('_', ' ').title()}

---

"""
        if data["sender_name"]:
            md += f"**From:** {data['sender_name']}\n"
        if data["sender_address"]:
            md += f"{data['sender_address']}\n"

        md += "\n"

        if data["recipient_name"]:
            md += f"**To:** {data['recipient_name']}\n"
        if data["recipient_address"]:
            md += f"{data['recipient_address']}\n"

        md += "\n---\n\n"

        if data["subject"]:
            md += f"**Subject:** {data['subject']}\n\n"
        if data["re_line"]:
            md += f"**RE:** {data['re_line']}\n\n"
        if data["reference_number"]:
            md += f"**Reference:** {data['reference_number']}\n\n"

        if data["recipient_name"]:
            md += f"Dear {data['recipient_name']},\n\n"
        else:
            md += "Dear Sir/Madam,\n\n"

        md += data["content"]
        md += "\n\nSincerely,\n\n"
        if data["sender_name"]:
            md += data["sender_name"]

        return md.encode('utf-8')

    def _generate_html(self, letter: Letter, data: Dict[str, Any]) -> bytes:
        """Generate HTML formatted letter."""
        data = {key: html.escape(value) for key, value in data.items()}
        markup = f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="UTF-8">
    <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
    <title>{data['title']}</title>
    <style>
        body {{ font-family: 'Times New Roman', serif; max-width: 800px; margin: 40px auto; padding: 20px; }}
        .header {{ margin-bottom: 30px; }}
        .date {{ margin: 20px 0; }}
        .recipient {{ margin-bottom: 20px; }}
        .subject {{ font-weight: bold; margin-bottom: 20px; }}
        .salutation {{ margin-bottom: 15px; }}
        .body {{ line-height: 1.6; margin-bottom: 30px; white-space: pre-wrap; }}
        .closing {{ margin-top: 30px; }}
        .signature {{ margin-top: 40px; }}
    </style>
</head>
<body>
    <div class="header">
"""
        if data["sender_name"]:
            markup += f"        <div>{data['sender_name']}</div>\n"
        if data["sender_address"]:
            markup += f"        <div>{data['sender_address']}</div>\n"
        if data["sender_email"]:
            markup += f"        <div>{data['sender_email']}</div>\n"

        markup += f"""    </div>
    <div class="date">{data['date']}</div>
    <div class="recipient">
"""
        if data["recipient_name"]:
            markup += f"        <div>{data['recipient_name']}</div>\n"
        if data["recipient_address"]:
            markup += f"        <div>{data['recipient_address']}</div>\n"

        markup += "    </div>\n"

        if data["subject"]:
            markup += f"    <div class='subject'>Subject: {data['subject']}</div>\n"
        if data["re_line"]:
            markup += f"    <div class='subject'>RE: {data['re_line']}</div>\n"
        if data["reference_number"]:
            markup += f"    <div>Reference: {data['reference_number']}</div>\n"

        salutation = f"Dear {data['recipient_name']}:" if data["recipient_name"] else "Dear Sir/Madam:"
        markup += f"""    <div class="salutation">{salutation}</div>
    <div class="body">{data['content']}</div>
    <div class="closing">Sincerely,</div>
"""
        if data["sender_name"]:
            markup += f"    <div class='signature'>{data['sender_name']}</div>\n"

        markup += "</body>\n</html>"

        return markup.encode('utf-8')

    def _generate_pdf(self, letter: Letter, data: Dict[str, Any]) -> bytes:
        """Generate PDF formatted letter using reportlab."""
        try:
            from reportlab.lib.pagesizes import letter as LETTER_SIZE
            from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
            from reportlab.lib.units import inch
            from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer
            from io import BytesIO
        except ImportError:
            raise RuntimeError("PDF exporter unavailable")

        buffer = BytesIO()
        doc = SimpleDocTemplate(buffer, pagesize=LETTER_SIZE,
                                leftMargin=1*inch, rightMargin=1*inch,
                                topMargin=1*inch, bottomMargin=1*inch)
        styles = getSampleStyleSheet()
        story = []

        # Define styles
        normal_style = ParagraphStyle(
            'LetterNormal',
            parent=styles['Normal'],
            fontName='Times-Roman',
            fontSize=12,
            leading=16,
        )
        bold_style = ParagraphStyle(
            'LetterBold',
            parent=normal_style,
            fontName='Times-Bold',
        )

        # Bound each ReportLab layout operation, including a field containing
        # one long word. Escape after wrapping to preserve complete entities.
        wrapper = textwrap.TextWrapper(
            width=1024, expand_tabs=False, replace_whitespace=False, break_on_hyphens=False,
        )

        def add_paragraph(value, style=normal_style, label=""):
            for line in value.splitlines():
                for chunk in wrapper.wrap(line) or [""]:
                    markup = html.escape(chunk)
                    if label:
                        markup = f"<b>{label}:</b> {markup}"
                        label = ""
                    story.append(Paragraph(markup, style))

        add_paragraph(data["sender_name"], bold_style)
        add_paragraph(data["sender_address"])
        add_paragraph(data["sender_email"])
        story.append(Spacer(1, 24))
        add_paragraph(data["date"])
        story.append(Spacer(1, 24))
        add_paragraph(data["recipient_name"])
        add_paragraph(data["recipient_address"])
        story.append(Spacer(1, 24))
        for field, label in (("subject", "Subject"), ("re_line", "RE"), ("reference_number", "Reference")):
            add_paragraph(data[field], label=label)
        if data["subject"] or data["re_line"] or data["reference_number"]:
            story.append(Spacer(1, 18))
        add_paragraph(f"Dear {data['recipient_name']}:" if data["recipient_name"] else "Dear Sir/Madam:")
        story.append(Spacer(1, 12))
        for para in data["content"].split('\n\n'):
            if para.strip():
                add_paragraph(para)
                story.append(Spacer(1, 12))
        story.append(Spacer(1, 24))
        add_paragraph("Sincerely,")
        story.append(Spacer(1, 36))
        add_paragraph(data["sender_name"])

        doc.build(story)
        return buffer.getvalue()

    def _generate_docx(self, letter: Letter, data: Dict[str, Any]) -> bytes:
        """Generate DOCX formatted letter using python-docx."""
        try:
            from docx import Document
            from docx.shared import Pt, Inches
            from io import BytesIO
        except ImportError:
            raise RuntimeError("DOCX exporter unavailable")

        document = Document()

        # Set margins
        for section in document.sections:
            section.left_margin = Inches(1)
            section.right_margin = Inches(1)
            section.top_margin = Inches(1)
            section.bottom_margin = Inches(1)

        # Sender header
        if data["sender_name"]:
            p = document.add_paragraph()
            run = p.add_run(data["sender_name"])
            run.bold = True
            run.font.size = Pt(12)

        if data["sender_address"]:
            for line in data["sender_address"].split('\n'):
                p = document.add_paragraph(line)
                p.paragraph_format.space_after = Pt(0)

        if data["sender_email"]:
            p = document.add_paragraph(data["sender_email"])
            p.paragraph_format.space_after = Pt(0)

        # Blank line
        document.add_paragraph()

        # Date
        document.add_paragraph(data["date"])

        # Blank line
        document.add_paragraph()

        # Recipient
        if data["recipient_name"]:
            document.add_paragraph(data["recipient_name"])
        if data["recipient_address"]:
            for line in data["recipient_address"].split('\n'):
                p = document.add_paragraph(line)
                p.paragraph_format.space_after = Pt(0)

        # Blank line
        document.add_paragraph()

        # Subject/RE
        if data["subject"]:
            p = document.add_paragraph()
            p.add_run("Subject: ").bold = True
            p.add_run(data["subject"])

        if data["re_line"]:
            p = document.add_paragraph()
            p.add_run("RE: ").bold = True
            p.add_run(data["re_line"])

        if data["reference_number"]:
            p = document.add_paragraph()
            p.add_run("Reference: ").bold = True
            p.add_run(data["reference_number"])

        if data["subject"] or data["re_line"] or data["reference_number"]:
            document.add_paragraph()

        # Salutation
        salutation = f"Dear {data['recipient_name']}:" if data["recipient_name"] else "Dear Sir/Madam:"
        document.add_paragraph(salutation)

        # Blank line
        document.add_paragraph()

        # Body
        for para in data["content"].split('\n\n'):
            if para.strip():
                p = document.add_paragraph(para.strip())
                p.paragraph_format.space_after = Pt(12)

        # Closing
        document.add_paragraph()
        document.add_paragraph("Sincerely,")
        document.add_paragraph()
        document.add_paragraph()

        if data["sender_name"]:
            document.add_paragraph(data["sender_name"])

        # Save to buffer
        buffer = BytesIO()
        document.save(buffer)
        return buffer.getvalue()

    async def _save_letter(self, letter: Letter, update: bool = False) -> None:
        """Save a letter to the database."""
        if not self._db:
            raise RuntimeError("Letters database unavailable")

        import json
        tenant_id = str(self.get_tenant_id())
        data = (
            letter.id,
            letter.title,
            letter.letter_type.value,
            letter.status.value,
            letter.content,
            letter.template_id,
            letter.recipient_name,
            letter.recipient_address,
            letter.recipient_email,
            letter.sender_name,
            letter.sender_address,
            letter.sender_email,
            letter.subject,
            letter.reference_number,
            letter.re_line,
            letter.created_at.isoformat(),
            letter.updated_at.isoformat(),
            letter.finalized_at.isoformat() if letter.finalized_at else None,
            letter.sent_at.isoformat() if letter.sent_at else None,
            json.dumps(letter.metadata),
            tenant_id,
        )

        if update:
            await self._db.execute("""
                UPDATE arkham_letters SET
                    title=?, letter_type=?, status=?, content=?, template_id=?,
                    recipient_name=?, recipient_address=?, recipient_email=?,
                    sender_name=?, sender_address=?, sender_email=?,
                    subject=?, reference_number=?, re_line=?,
                    created_at=?, updated_at=?, finalized_at=?, sent_at=?,
                    metadata=?
                WHERE id=? AND tenant_id=? AND content_reviewed IS TRUE
            """, data[1:-1] + (letter.id, tenant_id))
        else:
            await self._db.execute("""
                INSERT INTO arkham_letters (
                    id, title, letter_type, status, content, template_id,
                    recipient_name, recipient_address, recipient_email,
                    sender_name, sender_address, sender_email,
                    subject, reference_number, re_line,
                    created_at, updated_at, finalized_at, sent_at,
                    metadata, tenant_id, content_reviewed
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, TRUE)
            """, data)

    async def _save_template(self, template: LetterTemplate, update: bool = False) -> None:
        """Save a template to the database."""
        if not self._db:
            raise RuntimeError("Letters database unavailable")

        import json
        tenant_id = str(self.get_tenant_id())
        data = (
            template.id,
            template.name,
            template.letter_type.value,
            template.description,
            template.content_template,
            template.subject_template,
            json.dumps(template.placeholders),
            json.dumps(template.required_placeholders),
            template.default_sender_name,
            template.default_sender_address,
            template.default_sender_email,
            template.created_at.isoformat(),
            template.updated_at.isoformat(),
            json.dumps(template.metadata),
            tenant_id,
        )

        if update:
            await self._db.execute("""
                UPDATE arkham_letter_templates SET
                    name=?, letter_type=?, description=?,
                    content_template=?, subject_template=?,
                    placeholders=?, required_placeholders=?,
                    default_sender_name=?, default_sender_address=?, default_sender_email=?,
                    created_at=?, updated_at=?, metadata=?
                WHERE id=? AND tenant_id=?
            """, data[1:-1] + (template.id, tenant_id))
        else:
            await self._db.execute("""
                INSERT INTO arkham_letter_templates (
                    id, name, letter_type, description,
                    content_template, subject_template,
                    placeholders, required_placeholders,
                    default_sender_name, default_sender_address, default_sender_email,
                    created_at, updated_at, metadata, tenant_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, data)

    def _row_to_letter(self, row: Dict[str, Any]) -> Letter:
        """Convert database row to Letter object."""
        import json
        return Letter(
            id=row["id"],
            title=row["title"],
            letter_type=LetterType(row["letter_type"]),
            status=LetterStatus(row["status"]),
            content=row["content"] or "",
            template_id=row["template_id"],
            recipient_name=row["recipient_name"],
            recipient_address=row["recipient_address"],
            recipient_email=row["recipient_email"],
            sender_name=row["sender_name"],
            sender_address=row["sender_address"],
            sender_email=row["sender_email"],
            subject=row["subject"],
            reference_number=row["reference_number"],
            re_line=row["re_line"],
            created_at=datetime.fromisoformat(row["created_at"]) if row["created_at"] else datetime.utcnow(),
            updated_at=datetime.fromisoformat(row["updated_at"]) if row["updated_at"] else datetime.utcnow(),
            finalized_at=datetime.fromisoformat(row["finalized_at"]) if row["finalized_at"] else None,
            sent_at=datetime.fromisoformat(row["sent_at"]) if row["sent_at"] else None,
            last_export_format=ExportFormat(row["last_export_format"]) if row["last_export_format"] else None,
            last_export_path=_download_url(row["id"]) if row["has_export"] else None,
            last_exported_at=datetime.fromisoformat(row["last_exported_at"]) if row["last_exported_at"] else None,
            metadata=json.loads(row["metadata"] or "{}"),
        )

    def _row_to_template(self, row: Dict[str, Any]) -> LetterTemplate:
        """Convert database row to LetterTemplate object."""
        import json
        return LetterTemplate(
            id=row["id"],
            name=row["name"],
            letter_type=LetterType(row["letter_type"]),
            description=row["description"] or "",
            content_template=row["content_template"],
            subject_template=row["subject_template"],
            placeholders=json.loads(row["placeholders"] or "[]"),
            required_placeholders=json.loads(row["required_placeholders"] or "[]"),
            default_sender_name=row["default_sender_name"],
            default_sender_address=row["default_sender_address"],
            default_sender_email=row["default_sender_email"],
            created_at=datetime.fromisoformat(row["created_at"]) if row["created_at"] else datetime.utcnow(),
            updated_at=datetime.fromisoformat(row["updated_at"]) if row["updated_at"] else datetime.utcnow(),
            metadata=json.loads(row["metadata"] or "{}"),
        )
