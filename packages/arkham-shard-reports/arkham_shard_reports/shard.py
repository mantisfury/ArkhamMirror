"""
Reports Shard - Main Shard Implementation

Analytical report generation for ArkhamFrame - creates summary reports,
entity profiles, timeline reports, and custom analytical outputs.
"""

import json
import logging
import re
import tempfile
from datetime import datetime
from html import escape
from pathlib import Path
from typing import Any, Dict, List, Optional
from uuid import uuid4

from arkham_frame import ArkhamShard

from .models import (
    Report,
    ReportFilter,
    ReportFormat,
    ReportGenerationResult,
    ReportSchedule,
    ReportStatistics,
    ReportStatus,
    ReportTemplate,
    ReportType,
)
from .sources import ReportInputError, fetch_report_content
from .shared_output import markup_text, shared_document_html, shared_document_text

logger = logging.getLogger(__name__)

# Exclude the potentially large artifact from list and detail lookups.
_REPORT_FIELDS = """id, report_type, title, status, created_at, completed_at, parameters,
    output_format, file_size, error, metadata, tenant_scoped, artifact IS NOT NULL AS has_artifact"""



_OWNED_SCHEDULES = """FROM arkham_report_schedules s JOIN arkham_report_templates t
    ON t.id = s.template_id AND t.tenant_id = s.tenant_id WHERE s.tenant_id = :tenant_id"""


class ReportsShard(ArkhamShard):
    """
    Reports Shard - Generates analytical reports from investigation data.

    This shard provides:
    - Report generation in multiple formats (HTML, PDF, Markdown, JSON)
    - Reusable report templates
    - Scheduled report generation
    - Summary, entity, timeline, and custom reports
    - Report statistics and management
    """

    name = "reports"
    version = "0.1.2"
    description = "Analytical report generation - summary reports, entity profiles, timeline reports"

    def __init__(self):
        super().__init__()  # Auto-loads manifest from shard.yaml
        self.frame = None
        self._db = None
        self._events = None
        self._llm = None
        self._storage = None
        self._workers = None
        self._initialized = False

    async def initialize(self, frame) -> None:
        """Initialize shard with frame services."""
        self.frame = frame
        self._db = frame.database
        self._events = frame.events
        self._llm = getattr(frame, "llm", None)
        self._storage = getattr(frame, "storage", None)
        self._workers = getattr(frame, "workers", None)

        # Create database schema
        await self._create_schema()

        # Register self in app state for API access
        if hasattr(frame, "app") and frame.app:
            frame.app.state.reports_shard = self

        self._initialized = True
        logger.info(f"ReportsShard initialized (v{self.version})")

    async def shutdown(self) -> None:
        """Clean shutdown of shard."""
        self._initialized = False
        logger.info("ReportsShard shutdown complete")

    def get_routes(self):
        """Return FastAPI router for this shard."""
        from .api import router
        return router

    # === Database Schema ===

    async def _create_schema(self) -> None:
        """Create database tables for reports shard."""
        if not self._db:
            logger.warning("Database not available, skipping schema creation")
            return

        # Reports table
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS arkham_reports (
                id TEXT PRIMARY KEY,
                report_type TEXT NOT NULL,
                title TEXT NOT NULL,
                status TEXT DEFAULT 'pending',

                created_at TEXT,
                completed_at TEXT,

                parameters TEXT DEFAULT '{}',
                output_format TEXT,
                file_path TEXT,
                file_size INTEGER,

                error TEXT,
                metadata TEXT DEFAULT '{}'
            )
        """)

        # Templates table
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS arkham_report_templates (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                report_type TEXT NOT NULL,
                description TEXT,

                parameters_schema TEXT DEFAULT '{}',
                default_format TEXT,
                template_content TEXT,

                created_at TEXT,
                updated_at TEXT,
                metadata TEXT DEFAULT '{}'
            )
        """)

        # Schedules table
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS arkham_report_schedules (
                id TEXT PRIMARY KEY,
                template_id TEXT NOT NULL,
                cron_expression TEXT NOT NULL,
                enabled INTEGER DEFAULT 1,

                last_run TEXT,
                next_run TEXT,

                parameters TEXT DEFAULT '{}',
                output_format TEXT,
                retention_days INTEGER DEFAULT 30,
                email_recipients TEXT DEFAULT '[]',

                metadata TEXT DEFAULT '{}',
                FOREIGN KEY (template_id) REFERENCES arkham_report_templates(id)
            )
        """)

        # Create indexes for common queries
        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_reports_status ON arkham_reports(status)
        """)
        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_reports_type ON arkham_reports(report_type)
        """)
        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_reports_created ON arkham_reports(created_at)
        """)
        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_schedules_template ON arkham_report_schedules(template_id)
        """)
        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_schedules_enabled ON arkham_report_schedules(enabled)
        """)

        # A historical row without a known owner must stay unassigned.
        for table in ("arkham_reports", "arkham_report_templates", "arkham_report_schedules"):
            await self._db.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id UUID")

        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_reports_tenant
            ON arkham_reports(tenant_id)
        """)

        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_report_templates_tenant
            ON arkham_report_templates(tenant_id)
        """)

        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_report_schedules_tenant
            ON arkham_report_schedules(tenant_id)
        """)

        # A pre-upgrade file can contain data collected without tenant context.
        # Only artifacts produced by the tenant-scoped generator enter this column.
        await self._db.execute("""
            ALTER TABLE arkham_reports ADD COLUMN IF NOT EXISTS artifact BYTEA,
                                      ADD COLUMN IF NOT EXISTS tenant_scoped BOOLEAN NOT NULL DEFAULT FALSE
        """)
        logger.debug("Reports schema created/verified")

    # === Public API Methods - Reports ===

    async def generate_report(
        self,
        report_type: ReportType,
        title: str,
        parameters: Optional[Dict[str, Any]] = None,
        output_format: ReportFormat = ReportFormat.HTML,
        template_id: Optional[str] = None,
    ) -> Report:
        """Generate a new report."""
        self.get_tenant_id()
        parameters = parameters or {}
        self._validate_parameters(parameters)
        if not 1 <= len(title) <= 500:
            raise ReportInputError("Report titles must contain 1 to 500 characters.")
        report_id = str(uuid4())
        now = datetime.utcnow()

        report = Report(
            id=report_id,
            report_type=report_type,
            title=title,
            status=ReportStatus.PENDING,
            created_at=now,
            parameters=parameters,
            output_format=output_format,
        )

        await self._save_report(report)

        await self._notify("reports.report.scheduled", {
            "report_id": report_id, "report_type": report_type.value, "title": title, "output_format": output_format.value,
        })

        # Report data must be gathered in the requesting tenant context.
        await self._generate_report_inline(report)
        return report

    async def get_report(self, report_id: str) -> Optional[Report]:
        """Get a report by ID."""
        if not self._db:
            return None

        tenant_id = self.get_tenant_id()
        row = await self._db.fetch_one(
            f"SELECT {_REPORT_FIELDS} FROM arkham_reports WHERE id = :report_id AND tenant_id = :tenant_id",
            {"report_id": report_id, "tenant_id": str(tenant_id)},
        )
        return self._row_to_report(row) if row else None

    async def list_reports(
        self,
        filter: Optional[ReportFilter] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> List[Report]:
        """List reports with optional filtering."""
        if not self._db:
            return []

        query = f"SELECT {_REPORT_FIELDS} FROM arkham_reports WHERE tenant_id = :tenant_id"
        params: Dict[str, Any] = {"tenant_id": str(self.get_tenant_id())}

        if filter:
            if filter.status:
                query += " AND status = :status"
                params["status"] = filter.status.value
            if filter.report_type:
                query += " AND report_type = :report_type"
                params["report_type"] = filter.report_type.value
            if filter.output_format:
                query += " AND output_format = :output_format"
                params["output_format"] = filter.output_format.value
            if filter.search_text:
                query += " AND title LIKE :search_text"
                params["search_text"] = f"%{filter.search_text}%"

        query += " ORDER BY created_at DESC LIMIT :limit OFFSET :offset"
        params["limit"] = limit
        params["offset"] = offset

        rows = await self._db.fetch_all(query, params)
        return [self._row_to_report(row) for row in rows]

    async def delete_report(self, report_id: str) -> bool:
        """Delete a report."""
        if not self._db:
            return False

        report = await self.get_report(report_id)
        if not report:
            return False

        await self._db.execute(
            "DELETE FROM arkham_reports WHERE id = :id AND tenant_id = :tenant_id",
            {"id": report_id, "tenant_id": str(self.get_tenant_id())},
        )

        return True

    async def get_count(self, status: Optional[str] = None) -> int:
        """Get count of reports, optionally filtered by status."""
        if not self._db:
            return 0

        query = "SELECT COUNT(*) AS count FROM arkham_reports WHERE tenant_id = :tenant_id"
        params = {"tenant_id": str(self.get_tenant_id())}
        if status:
            query += " AND status = :status"
            params["status"] = status
        result = await self._db.fetch_one(query, params)
        return result["count"] if result else 0

    # === Public API Methods - Templates ===

    async def create_template(
        self,
        name: str,
        report_type: ReportType,
        description: str,
        parameters_schema: Optional[Dict[str, Any]] = None,
        default_format: ReportFormat = ReportFormat.HTML,
        template_content: str = "",
    ) -> ReportTemplate:
        """Create a new report template."""
        template_id = str(uuid4())
        now = datetime.utcnow()

        template = ReportTemplate(
            id=template_id,
            name=name,
            report_type=report_type,
            description=description,
            parameters_schema=parameters_schema or {},
            default_format=default_format,
            template_content=template_content,
            created_at=now,
            updated_at=now,
        )

        await self._save_template(template)

        await self._notify("reports.template.created", {
            "template_id": template_id, "name": name, "report_type": report_type.value,
        })

        return template

    async def get_template(self, template_id: str) -> Optional[ReportTemplate]:
        """Get a template by ID."""
        if not self._db:
            return None

        tenant_id = self.get_tenant_id()
        row = await self._db.fetch_one(
            "SELECT * FROM arkham_report_templates WHERE id = :template_id AND tenant_id = :tenant_id",
            {"template_id": template_id, "tenant_id": str(tenant_id)},
        )
        return self._row_to_template(row) if row else None

    async def list_templates(
        self,
        report_type: Optional[ReportType] = None,
        limit: int = 100,
        offset: int = 0,
    ) -> List[ReportTemplate]:
        """List report templates."""
        if not self._db:
            return []

        query = "SELECT * FROM arkham_report_templates WHERE tenant_id = :tenant_id"
        params: Dict[str, Any] = {"tenant_id": str(self.get_tenant_id())}

        if report_type:
            query += " AND report_type = :report_type"
            params["report_type"] = report_type.value

        query += " ORDER BY name LIMIT :limit OFFSET :offset"
        params["limit"] = limit
        params["offset"] = offset

        rows = await self._db.fetch_all(query, params)
        return [self._row_to_template(row) for row in rows]

    # === Public API Methods - Schedules ===

    async def create_schedule(
        self,
        template_id: str,
        cron_expression: str,
        parameters: Optional[Dict[str, Any]] = None,
        output_format: ReportFormat = ReportFormat.HTML,
        retention_days: int = 30,
    ) -> ReportSchedule:
        """Create a new report schedule."""
        self._validate_parameters(parameters or {})
        if not await self.get_template(template_id):
            raise LookupError("Report template not found")
        schedule_id = str(uuid4())

        schedule = ReportSchedule(
            id=schedule_id,
            template_id=template_id,
            cron_expression=cron_expression,
            enabled=True,
            parameters=parameters or {},
            output_format=output_format,
            retention_days=retention_days,
        )

        await self._save_schedule(schedule)

        await self._notify("reports.schedule.created", {
            "schedule_id": schedule_id, "template_id": template_id, "cron_expression": cron_expression,
        })

        return schedule

    async def list_schedules(
        self,
        enabled_only: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> List[ReportSchedule]:
        """List report schedules."""
        if not self._db:
            return []

        query = f"SELECT s.* {_OWNED_SCHEDULES}"
        params: Dict[str, Any] = {"tenant_id": str(self.get_tenant_id())}

        if enabled_only:
            query += " AND enabled = 1"

        query += " ORDER BY next_run LIMIT :limit OFFSET :offset"
        params["limit"] = limit
        params["offset"] = offset

        rows = await self._db.fetch_all(query, params)
        return [self._row_to_schedule(row) for row in rows]

    async def delete_schedule(self, schedule_id: str) -> bool:
        """Delete a report schedule."""
        if not self._db:
            return False

        params = {"id": schedule_id, "tenant_id": str(self.get_tenant_id())}
        if not await self._db.fetch_one(
            "SELECT id FROM arkham_report_schedules WHERE id = :id AND tenant_id = :tenant_id", params
        ):
            return False
        await self._db.execute(
            "DELETE FROM arkham_report_schedules WHERE id = :id AND tenant_id = :tenant_id", params
        )
        return True

    # === Statistics ===

    async def get_statistics(self) -> ReportStatistics:
        """Get statistics about reports in the system."""
        if not self._db:
            return ReportStatistics()

        tenant_id = self.get_tenant_id()
        tenant_filter = " WHERE tenant_id = :tenant_id"
        tenant_filter_and = " AND tenant_id = :tenant_id"
        params = {"tenant_id": str(tenant_id)}

        # Total reports
        total = await self._db.fetch_one(
            f"SELECT COUNT(*) as count FROM arkham_reports{tenant_filter}",
            params,
        )
        total_reports = total["count"] if total else 0

        # By status
        status_rows = await self._db.fetch_all(
            f"SELECT status, COUNT(*) as count FROM arkham_reports{tenant_filter} GROUP BY status",
            params,
        )
        by_status = {row["status"]: row["count"] for row in status_rows}

        # By type
        type_rows = await self._db.fetch_all(
            f"SELECT report_type, COUNT(*) as count FROM arkham_reports{tenant_filter} GROUP BY report_type",
            params,
        )
        by_type = {row["report_type"]: row["count"] for row in type_rows}

        # By format
        format_rows = await self._db.fetch_all(
            f"SELECT output_format, COUNT(*) as count FROM arkham_reports{tenant_filter} GROUP BY output_format",
            params,
        )
        by_format = {row["output_format"]: row["count"] for row in format_rows}

        # Templates and schedules
        templates = await self._db.fetch_one(
            f"SELECT COUNT(*) as count FROM arkham_report_templates{tenant_filter}",
            params,
        )
        schedules = await self._db.fetch_one(
            f"SELECT COUNT(*) as count {_OWNED_SCHEDULES}",
            params,
        )
        active_schedules = await self._db.fetch_one(
            f"SELECT COUNT(*) as count {_OWNED_SCHEDULES} AND s.enabled = 1",
            params,
        )

        # File sizes
        file_size = await self._db.fetch_one(
            f"SELECT SUM(file_size) as total FROM arkham_reports WHERE file_size IS NOT NULL{tenant_filter_and}",
            params,
        )

        return ReportStatistics(
            total_reports=total_reports,
            by_status=by_status,
            by_type=by_type,
            by_format=by_format,
            total_templates=templates["count"] if templates else 0,
            total_schedules=schedules["count"] if schedules else 0,
            active_schedules=active_schedules["count"] if active_schedules else 0,
            total_file_size_bytes=file_size["total"] if file_size and file_size["total"] else 0,
        )

    # === Private Helper Methods ===

    @staticmethod
    def _validate_parameters(parameters: dict) -> None:
        if "endpoints" in parameters:
            raise ReportInputError("Custom endpoint URLs are unsupported. Use a shared template or a standard report.")
        if len(json.dumps(parameters)) > 512_000:
            raise ReportInputError("Report parameters exceed the size limit.")

    async def _notify(self, event_type: str, payload: dict) -> None:
        """Notify private shard subscribers after persistence succeeds."""
        if self._events:
            try:
                await self._events.emit(event_type, payload, source=self.name)
            except Exception:
                logger.warning("Report event delivery failed for %s", event_type)

    def _parse_jsonb(self, value: Any, default: Any = None) -> Any:
        """Parse a JSONB field that may be str, dict, list, or None.

        PostgreSQL JSONB with SQLAlchemy may return:
        - Already parsed Python objects (dict, list, bool, int, float)
        - String that IS the value (when JSON string was stored, e.g., "SHATTERED")
        - String that needs parsing (raw JSON, e.g., '{"key": "value"}')
        """
        if value is None:
            return default
        if isinstance(value, (dict, list, bool, int, float)):
            return value
        if isinstance(value, str):
            if not value or value.strip() == "":
                return default
            # Try to parse as JSON first (for complex values)
            try:
                import json
                return json.loads(value)
            except json.JSONDecodeError:
                # If it's not valid JSON, it's already the string value
                # (e.g., JSONB stored "SHATTERED" comes back as 'SHATTERED')
                return value
        return default

    async def _generate_report_inline(self, report: Report) -> ReportGenerationResult:
        """Generate the snapshot in the active tenant context."""
        import time
        start_time = time.time()

        try:
            # Update status to generating
            report.status = ReportStatus.GENERATING
            await self._save_report(report, update=True)

            # Generate content by fetching real data
            artifact = await self._generate_content(report)

            # Update status to completed
            report.status = ReportStatus.COMPLETED
            report.completed_at = datetime.utcnow()
            report.file_path = f"/api/reports/{report.id}/download"
            report.file_size = len(artifact)
            await self._save_report(report, update=True, artifact=artifact)

            processing_time = (time.time() - start_time) * 1000

            await self._notify("reports.report.generated", {
                "report_id": report.id, "report_type": report.report_type.value, "processing_time_ms": processing_time,
            })

            return ReportGenerationResult(
                report_id=report.id,
                success=True,
                file_path=report.file_path,
                file_size=report.file_size,
                processing_time_ms=processing_time,
            )

        except Exception as e:
            logger.warning("Report %s generation failed (%s)", report.id, type(e).__name__)
            report.status = ReportStatus.FAILED
            report.error = str(e) if isinstance(e, ReportInputError) else "Report generation failed. Check that its source shards are installed."
            report.file_path = None
            report.file_size = None
            await self._save_report(report, update=True)

            await self._notify("reports.report.failed", {"report_id": report.id, "error": report.error})

            return ReportGenerationResult(
                report_id=report.id,
                success=False,
                errors=[report.error],
            )

    async def get_artifact(self, report_id: str) -> bytes | None:
        """Read only bytes generated by the tenant-aware renderer for this report."""
        row = await self._db.fetch_one(
            """SELECT artifact FROM arkham_reports WHERE id = :id AND tenant_id = :tenant_id
               AND status = 'completed' AND tenant_scoped AND artifact IS NOT NULL""",
            {"id": report_id, "tenant_id": str(self.get_tenant_id())},
        )
        return bytes(row["artifact"]) if row else None

    async def _generate_content(self, report: Report) -> bytes:
        """Render into a private scratch directory, then persist the completed snapshot."""
        content = await fetch_report_content(self._db, str(self.get_tenant_id()), report)
        generator = {
            ReportFormat.PDF: self._generate_pdf, ReportFormat.HTML: self._generate_html,
            ReportFormat.MARKDOWN: self._generate_markdown, ReportFormat.JSON: self._generate_json,
        }[report.output_format]
        with tempfile.TemporaryDirectory(prefix="arkham-report-") as directory:
            path = Path(directory) / "output"
            await generator(str(path), report, {"content": content})
            if path.stat().st_size > 8 * 1024 * 1024:
                raise ReportInputError("Report exceeds the 8 MiB export limit. Narrow the selection.")
            return path.read_bytes()

    # === Format Generators ===

    async def _generate_pdf(self, file_path: str, report: Report, data: Dict[str, Any]) -> None:
        """Generate PDF report using reportlab."""
        try:
            from reportlab.lib import colors
            from reportlab.lib.pagesizes import letter
            from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
            from reportlab.lib.units import inch
            from reportlab.platypus import (
                SimpleDocTemplate,
                Paragraph,
                Spacer,
                Table,
                TableStyle,
                PageBreak,
            )
        except ImportError:
            raise ReportInputError("PDF support is unavailable. Choose another format.")

        doc = SimpleDocTemplate(file_path, pagesize=letter)
        styles = getSampleStyleSheet()
        story = []

        # Title
        title_style = ParagraphStyle(
            "CustomTitle",
            parent=styles["Heading1"],
            fontSize=20,
            spaceAfter=20,
            textColor=colors.darkblue,
        )
        story.append(Paragraph(escape(report.title), title_style))
        story.append(Spacer(1, 12))

        # Report metadata
        info_style = styles["Normal"]
        story.append(Paragraph(f"<b>Report Type:</b> {report.report_type.value.replace('_', ' ').title()}", info_style))
        story.append(Paragraph(f"<b>Generated:</b> {datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S UTC')}", info_style))
        story.append(Paragraph(f"<b>Report ID:</b> {markup_text(report.id[:8])}...", info_style))
        story.append(Spacer(1, 20))

        # Content based on report type
        content = data.get("content", {})

        if report.report_type == ReportType.SUMMARY:
            self._add_summary_to_pdf(story, content, styles)
        elif report.report_type == ReportType.ENTITY_PROFILE:
            self._add_entity_profile_to_pdf(story, content, styles)
        elif report.report_type == ReportType.TIMELINE:
            self._add_timeline_to_pdf(story, content, styles)
        elif report.report_type == ReportType.CONTRADICTION:
            self._add_contradictions_to_pdf(story, content, styles)
        elif report.report_type == ReportType.ACH_ANALYSIS:
            self._add_ach_to_pdf(story, content, styles)
        elif report.report_type == ReportType.CUSTOM and "rendered_content" in content:
            template_name = escape(content.get("template_name", ""))
            story.append(Paragraph(f"Generated from template: {template_name}", info_style))
            for line in shared_document_text(content["rendered_content"]).splitlines():
                if line:
                    for start in range(0, len(line), 2000):
                        story.append(Paragraph(escape(line[start:start + 2000]), info_style))
                else:
                    story.append(Spacer(1, 10))
        else:
            self._add_generic_to_pdf(story, content, styles)

        doc.build(story)

    def _add_summary_to_pdf(self, story, content, styles):
        """Add summary content to PDF."""
        from reportlab.platypus import Paragraph, Spacer, Table, TableStyle
        from reportlab.lib import colors

        heading_style = styles["Heading2"]
        normal_style = styles["Normal"]

        story.append(Paragraph("System Summary", heading_style))
        story.append(Spacer(1, 10))

        # Documents
        docs = content.get("documents", {})
        story.append(Paragraph(f"<b>Documents:</b> {markup_text(docs.get('total', 0))} total", normal_style))

        # Entities
        entities = content.get("entities", {})
        story.append(Paragraph(f"<b>Entities:</b> {markup_text(entities.get('total', 0))} total", normal_style))
        by_type = entities.get("by_type", {})
        if by_type:
            for etype, count in list(by_type.items())[:5]:
                story.append(Paragraph(f"  - {markup_text(etype)}: {markup_text(count)}", normal_style))

        # Claims
        claims = content.get("claims", {})
        story.append(Paragraph(f"<b>Claims:</b> {markup_text(claims.get('total', 0))} total", normal_style))

        # Contradictions
        contradictions = content.get("contradictions", {})
        story.append(Paragraph(
            f"<b>Contradictions:</b> {markup_text(contradictions.get('total', 0))} total",
            normal_style
        ))

        # Anomalies
        anomalies = content.get("anomalies", {})
        story.append(Paragraph(f"<b>Anomalies:</b> {markup_text(anomalies.get('total', 0))} total", normal_style))

        # Timeline
        timeline = content.get("timeline_events", {})
        story.append(Paragraph(f"<b>Timeline Events:</b> {markup_text(timeline.get('total', 0))}", normal_style))

        story.append(Spacer(1, 20))

    def _add_entity_profile_to_pdf(self, story, content, styles):
        """Add entity profile to PDF."""
        from reportlab.platypus import Paragraph, Spacer

        heading_style = styles["Heading2"]
        normal_style = styles["Normal"]

        entity = content.get("entity", {})
        if not entity:
            story.append(Paragraph("Entity not found", normal_style))
            return

        story.append(Paragraph(f"Entity Profile: {markup_text(entity.get('name', 'Unknown'))}", heading_style))
        story.append(Spacer(1, 10))

        story.append(Paragraph(f"<b>Type:</b> {markup_text(entity.get('entity_type', 'N/A'))}", normal_style))
        story.append(Paragraph(f"<b>ID:</b> {markup_text(entity.get('id', 'N/A'))}", normal_style))

        # Relationships
        relationships = content.get("relationships", [])
        if relationships:
            story.append(Spacer(1, 10))
            story.append(Paragraph(f"<b>Relationships ({len(relationships)}):</b>", normal_style))
            for rel in relationships[:10]:
                story.append(Paragraph(
                    f"  - {markup_text(rel.get('relationship_type', 'related to'))} {markup_text(rel.get('target_name', 'Unknown'))}",
                    normal_style
                ))

        # Claims
        claims = content.get("claims", [])
        if claims:
            story.append(Spacer(1, 10))
            story.append(Paragraph(f"<b>Related Claims ({len(claims)}):</b>", normal_style))
            for claim in claims[:5]:
                text = claim.get("text", "")[:100]
                story.append(Paragraph(f"  - {markup_text(text)}...", normal_style))

        story.append(Spacer(1, 20))

    def _add_timeline_to_pdf(self, story, content, styles):
        """Add timeline content to PDF."""
        from reportlab.platypus import Paragraph, Spacer

        heading_style = styles["Heading2"]
        normal_style = styles["Normal"]

        story.append(Paragraph("Timeline Report", heading_style))
        story.append(Spacer(1, 10))

        stats = content.get("stats", {})
        story.append(Paragraph(f"<b>Total Events:</b> {markup_text(stats.get('total_events', 0))}", normal_style))
        story.append(Spacer(1, 10))

        events = content.get("events", [])
        if events:
            story.append(Paragraph("<b>Events:</b>", normal_style))
            for event in events[:50]:
                date = event.get("date_start", "Unknown date")
                text = event.get("text", "")[:150]
                story.append(Paragraph(f"<b>{markup_text(date)}:</b> {markup_text(text)}", normal_style))
                story.append(Spacer(1, 4))

        conflicts = content.get("conflicts", [])
        if conflicts:
            story.append(Spacer(1, 10))
            story.append(Paragraph(f"<b>Temporal Conflicts ({len(conflicts)}):</b>", normal_style))
            for conflict in conflicts[:10]:
                story.append(Paragraph(f"  - {markup_text(conflict.get('description', 'Conflict'))}", normal_style))

        story.append(Spacer(1, 20))

    def _add_contradictions_to_pdf(self, story, content, styles):
        """Add contradictions to PDF."""
        from reportlab.platypus import Paragraph, Spacer

        heading_style = styles["Heading2"]
        normal_style = styles["Normal"]

        story.append(Paragraph("Contradiction Analysis", heading_style))
        story.append(Spacer(1, 10))

        stats = content.get("stats", {})
        story.append(Paragraph(f"<b>Total Contradictions:</b> {markup_text(stats.get('total', 0))}", normal_style))

        contradictions = content.get("contradictions", [])
        if contradictions:
            story.append(Spacer(1, 10))
            for i, c in enumerate(contradictions[:20]):
                story.append(Paragraph(f"<b>Contradiction {i+1}:</b>", normal_style))
                story.append(Paragraph(f"  Status: {markup_text(c.get('status', 'N/A'))}", normal_style))
                story.append(Paragraph(f"  Severity: {markup_text(c.get('severity', 'N/A'))}", normal_style))
                story.append(Paragraph(f"  Type: {markup_text(c.get('contradiction_type', 'N/A'))}", normal_style))
                story.append(Spacer(1, 6))

        story.append(Spacer(1, 20))

    def _add_ach_to_pdf(self, story, content, styles):
        """Add ACH matrix content to PDF."""
        from reportlab.platypus import Paragraph, Spacer, Table, TableStyle
        from reportlab.lib import colors

        heading_style = styles["Heading2"]
        normal_style = styles["Normal"]

        # Check if single matrix or list
        if "matrix" in content:
            matrix = content.get("matrix", {})
            story.append(Paragraph(f"ACH Matrix: {markup_text(matrix.get('title', 'Untitled'))}", heading_style))
            story.append(Spacer(1, 10))

            story.append(Paragraph(f"<b>Description:</b> {markup_text(matrix.get('description', 'N/A'))}", normal_style))
            story.append(Paragraph(f"<b>Status:</b> {markup_text(matrix.get('status', 'N/A'))}", normal_style))

            hypotheses = content.get("hypotheses", [])
            if hypotheses:
                story.append(Spacer(1, 10))
                story.append(Paragraph(f"<b>Hypotheses ({len(hypotheses)}):</b>", normal_style))
                for h in hypotheses:
                    story.append(Paragraph(f"  - {markup_text(h.get('title', 'Untitled'))}", normal_style))

            evidence = content.get("evidence", [])
            if evidence:
                story.append(Spacer(1, 10))
                story.append(Paragraph(f"<b>Evidence Items ({len(evidence)}):</b>", normal_style))
                for e in evidence[:10]:
                    story.append(Paragraph(f"  - {markup_text(e.get('description', 'No description')[:100])}", normal_style))

        else:
            matrices = content.get("matrices", [])
            story.append(Paragraph(f"ACH Matrices ({len(matrices)})", heading_style))
            story.append(Spacer(1, 10))

            for m in matrices:
                story.append(Paragraph(f"<b>{markup_text(m.get('title', 'Untitled'))}</b>", normal_style))
                story.append(Paragraph(f"  Status: {markup_text(m.get('status', 'N/A'))}", normal_style))
                story.append(Spacer(1, 6))

        story.append(Spacer(1, 20))

    def _add_generic_to_pdf(self, story, content, styles):
        """Add generic content to PDF."""
        from reportlab.platypus import Paragraph, Spacer

        normal_style = styles["Normal"]

        story.append(Paragraph("<b>Report Content:</b>", normal_style))
        story.append(Spacer(1, 10))

        # Render content as key-value pairs
        def render_dict(d, indent=0):
            for key, value in d.items():
                prefix = "&nbsp;" * (indent * 4)
                if isinstance(value, dict):
                    story.append(Paragraph(f"{prefix}<b>{markup_text(key)}:</b>", normal_style))
                    render_dict(value, indent + 1)
                elif isinstance(value, list):
                    story.append(Paragraph(f"{prefix}<b>{markup_text(key)}:</b> [{len(value)} items]", normal_style))
                else:
                    story.append(Paragraph(f"{prefix}<b>{markup_text(key)}:</b> {markup_text(value)}", normal_style))

        if isinstance(content, dict):
            render_dict(content)
        else:
            story.append(Paragraph(markup_text(content), normal_style))

        story.append(Spacer(1, 20))

    async def _generate_html(self, file_path: str, report: Report, data: Dict[str, Any]) -> None:
        """Generate HTML report."""
        content = data.get("content", {})

        html = f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="UTF-8">
    <title>{escape(report.title)}</title>
    <style>
        body {{ font-family: Arial, sans-serif; margin: 40px; line-height: 1.6; }}
        h1 {{ color: #2c3e50; border-bottom: 2px solid #3498db; padding-bottom: 10px; }}
        h2 {{ color: #34495e; margin-top: 30px; }}
        .meta {{ color: #7f8c8d; font-size: 0.9em; margin-bottom: 20px; }}
        .section {{ margin: 20px 0; padding: 15px; background: #f9f9f9; border-radius: 5px; }}
        .stat {{ display: inline-block; margin: 10px 20px 10px 0; }}
        .stat-value {{ font-size: 24px; font-weight: bold; color: #2980b9; }}
        .stat-label {{ font-size: 12px; color: #7f8c8d; }}
        table {{ border-collapse: collapse; width: 100%; margin: 15px 0; }}
        th, td {{ border: 1px solid #ddd; padding: 8px; text-align: left; }}
        th {{ background-color: #3498db; color: white; }}
        tr:nth-child(even) {{ background-color: #f2f2f2; }}
    </style>
</head>
<body>
    <h1>{escape(report.title)}</h1>
    <div class="meta">
        <p><strong>Report Type:</strong> {report.report_type.value.replace('_', ' ').title()}</p>
        <p><strong>Generated:</strong> {datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S UTC')}</p>
        <p><strong>Report ID:</strong> {markup_text(report.id)}</p>
    </div>
"""

        # Add content based on report type
        if report.report_type == ReportType.SUMMARY:
            html += self._generate_summary_html(content)
        elif report.report_type == ReportType.ENTITY_PROFILE:
            html += self._generate_entity_profile_html(content)
        elif report.report_type == ReportType.TIMELINE:
            html += self._generate_timeline_html(content)
        elif report.report_type == ReportType.CUSTOM:
            html += self._generate_custom_html(content)
        else:
            html += f"<div class='section'><pre>{markup_text(json.dumps(content, indent=2, default=str))}</pre></div>"

        html += """
</body>
</html>"""

        with open(file_path, "w", encoding="utf-8") as f:
            f.write(html)

    def _generate_summary_html(self, content: Dict[str, Any]) -> str:
        """Generate summary HTML content."""
        docs = content.get("documents", {})
        entities = content.get("entities", {})
        claims = content.get("claims", {})
        contradictions = content.get("contradictions", {})
        anomalies = content.get("anomalies", {})
        timeline = content.get("timeline_events", {})

        return f"""
    <h2>System Overview</h2>
    <div class="section">
        <div class="stat"><div class="stat-value">{markup_text(docs.get('total', 0))}</div><div class="stat-label">Documents</div></div>
        <div class="stat"><div class="stat-value">{markup_text(entities.get('total', 0))}</div><div class="stat-label">Entities</div></div>
        <div class="stat"><div class="stat-value">{markup_text(claims.get('total', 0))}</div><div class="stat-label">Claims</div></div>
        <div class="stat"><div class="stat-value">{markup_text(contradictions.get('total', 0))}</div><div class="stat-label">Contradictions</div></div>
        <div class="stat"><div class="stat-value">{markup_text(anomalies.get('total', 0))}</div><div class="stat-label">Anomalies</div></div>
        <div class="stat"><div class="stat-value">{markup_text(timeline.get('total', 0))}</div><div class="stat-label">Timeline Events</div></div>
    </div>
"""

    def _generate_entity_profile_html(self, content: Dict[str, Any]) -> str:
        """Generate entity profile HTML content."""
        entity = content.get("entity", {})
        relationships = content.get("relationships", [])
        claims = content.get("claims", [])

        html = f"""
    <h2>Entity: {markup_text(entity.get('name', 'Unknown'))}</h2>
    <div class="section">
        <p><strong>Type:</strong> {markup_text(entity.get('entity_type', 'N/A'))}</p>
        <p><strong>ID:</strong> {markup_text(entity.get('id', 'N/A'))}</p>
    </div>
"""

        if relationships:
            html += "<h2>Relationships</h2><div class='section'><ul>"
            for rel in relationships[:20]:
                html += f"<li>{markup_text(rel.get('relationship_type', 'related to'))} {markup_text(rel.get('target_name', 'Unknown'))}</li>"
            html += "</ul></div>"

        if claims:
            html += "<h2>Related Claims</h2><div class='section'><ul>"
            for claim in claims[:10]:
                html += f"<li>{markup_text(claim.get('text', '')[:150])}...</li>"
            html += "</ul></div>"

        return html

    def _generate_timeline_html(self, content: Dict[str, Any]) -> str:
        """Generate timeline HTML content."""
        events = content.get("events", [])
        stats = content.get("stats", {})

        html = f"""
    <h2>Timeline Summary</h2>
    <div class="section">
        <p><strong>Total Events:</strong> {markup_text(stats.get('total_events', 0))}</p>
    </div>
    <h2>Events</h2>
    <table>
        <tr><th>Date</th><th>Event</th><th>Type</th></tr>
"""
        for event in events[:100]:
            html += f"<tr><td>{markup_text(event.get('date_start', 'N/A'))}</td><td>{markup_text(event.get('text', '')[:200])}</td><td>{markup_text(event.get('event_type', 'N/A'))}</td></tr>"

        html += "</table>"
        return html

    def _generate_custom_html(self, content: Dict[str, Any]) -> str:
        """Generate custom report HTML content."""
        if "rendered_content" not in content:
            return self._generate_summary_html(content)

        template_name = escape(content.get("template_name", "Custom Template"))
        rendered = shared_document_html(content["rendered_content"])
        return f"""
    <h2>Report Content</h2>
    <div class="section">
        <p><em>Generated from template: {template_name}</em></p>
    </div>
    <div class="section">
        {rendered}
    </div>
"""

    async def _generate_markdown(self, file_path: str, report: Report, data: Dict[str, Any]) -> None:
        """Generate Markdown report."""
        content = data.get("content", {})

        # Treat the title as a single line of literal Markdown text.
        title = re.sub(r"([^\w\s])", r"\\\1", " ".join(report.title.splitlines()))
        md = f"""# {title}

**Report Type:** {report.report_type.value.replace('_', ' ').title()}
**Generated:** {datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S UTC')}
**Report ID:** {report.id}

---

"""

        # Add content based on report type
        if report.report_type == ReportType.SUMMARY:
            docs = content.get("documents", {})
            entities = content.get("entities", {})
            claims = content.get("claims", {})
            md += f"""## System Summary

| Metric | Count |
|--------|-------|
| Documents | {docs.get('total', 0)} |
| Entities | {entities.get('total', 0)} |
| Claims | {claims.get('total', 0)} |
| Contradictions | {content.get('contradictions', {}).get('total', 0)} |
| Anomalies | {content.get('anomalies', {}).get('total', 0)} |
| Timeline Events | {content.get('timeline_events', {}).get('total', 0)} |

"""
        else:
            # Indented code cannot be terminated by backticks within document data.
            literal = json.dumps(content, indent=2, default=str)
            md += "## Content\n\n" + "\n".join("    " + line for line in literal.splitlines()) + "\n"

        with open(file_path, "w", encoding="utf-8") as f:
            f.write(md)

    async def _generate_json(self, file_path: str, report: Report, data: Dict[str, Any]) -> None:
        """Generate JSON report."""
        output = {
            "report_info": {
                "id": report.id,
                "title": report.title,
                "report_type": report.report_type.value,
                "generated_at": datetime.utcnow().isoformat(),
                "parameters": report.parameters,
            },
            "content": data.get("content", {}),
        }

        with open(file_path, "w", encoding="utf-8") as f:
            json.dump(output, f, indent=2, default=str)

    async def _save_report(self, report: Report, update: bool = False, artifact: bytes | None = None) -> None:
        """Save a report to the database."""
        if not self._db:
            raise RuntimeError("Reports database unavailable")

        tenant_id = self.get_tenant_id()
        params = {
            "id": report.id,
            "report_type": report.report_type.value,
            "title": report.title,
            "status": report.status.value,
            "created_at": report.created_at.isoformat(),
            "completed_at": report.completed_at.isoformat() if report.completed_at else None,
            "parameters": json.dumps(report.parameters),
            "output_format": report.output_format.value,
            "artifact": artifact,
            "file_size": report.file_size,
            "error": report.error,
            "metadata": json.dumps(report.metadata),
            "tenant_id": str(tenant_id),
        }

        if update:
            await self._db.execute("""
                UPDATE arkham_reports SET
                    report_type=:report_type, title=:title, status=:status, created_at=:created_at,
                    completed_at=:completed_at, parameters=:parameters, output_format=:output_format,
                    artifact=:artifact, file_size=:file_size, error=:error, metadata=:metadata
                WHERE id=:id AND tenant_id=:tenant_id
            """, params)
        else:
            await self._db.execute("""
                INSERT INTO arkham_reports (
                    id, report_type, title, status, created_at,
                    completed_at, parameters, output_format,
                    artifact, file_size, error, metadata, tenant_id, tenant_scoped
                ) VALUES (:id, :report_type, :title, :status, :created_at,
                    :completed_at, :parameters, :output_format,
                    :artifact, :file_size, :error, :metadata, :tenant_id, TRUE)
            """, params)

    async def _save_template(self, template: ReportTemplate) -> None:
        """Save a template to the database."""
        if not self._db:
            raise RuntimeError("Reports database unavailable")

        tenant_id = self.get_tenant_id()
        params = {
            "id": template.id,
            "name": template.name,
            "report_type": template.report_type.value,
            "description": template.description,
            "parameters_schema": json.dumps(template.parameters_schema),
            "default_format": template.default_format.value,
            "template_content": template.template_content,
            "created_at": template.created_at.isoformat(),
            "updated_at": template.updated_at.isoformat(),
            "metadata": json.dumps(template.metadata),
            "tenant_id": str(tenant_id),
        }

        await self._db.execute("""
            INSERT INTO arkham_report_templates (
                id, name, report_type, description,
                parameters_schema, default_format, template_content,
                created_at, updated_at, metadata, tenant_id
            ) VALUES (:id, :name, :report_type, :description,
                :parameters_schema, :default_format, :template_content,
                :created_at, :updated_at, :metadata, :tenant_id)
        """, params)

    async def _save_schedule(self, schedule: ReportSchedule) -> None:
        """Save a schedule to the database."""
        if not self._db:
            raise RuntimeError("Reports database unavailable")

        tenant_id = self.get_tenant_id()
        params = {
            "id": schedule.id,
            "template_id": schedule.template_id,
            "cron_expression": schedule.cron_expression,
            "enabled": 1 if schedule.enabled else 0,
            "last_run": schedule.last_run.isoformat() if schedule.last_run else None,
            "next_run": schedule.next_run.isoformat() if schedule.next_run else None,
            "parameters": json.dumps(schedule.parameters),
            "output_format": schedule.output_format.value,
            "retention_days": schedule.retention_days,
            "email_recipients": json.dumps(schedule.email_recipients),
            "metadata": json.dumps(schedule.metadata),
            "tenant_id": str(tenant_id),
        }

        await self._db.execute("""
            INSERT INTO arkham_report_schedules (
                id, template_id, cron_expression, enabled,
                last_run, next_run, parameters,
                output_format, retention_days, email_recipients, metadata, tenant_id
            ) VALUES (:id, :template_id, :cron_expression, :enabled,
                :last_run, :next_run, :parameters,
                :output_format, :retention_days, :email_recipients, :metadata, :tenant_id)
        """, params)

    def _row_to_report(self, row: Dict[str, Any]) -> Report:
        """Convert database row to Report object."""
        # Older shared reports cached an unscoped template lookup in their parameters.
        scoped = bool(row.get("tenant_scoped"))
        parameters = self._parse_jsonb(row.get("parameters"), {}) if scoped else {}
        return Report(
            id=row["id"],
            report_type=ReportType(row["report_type"]),
            title=row["title"],
            status=ReportStatus(row["status"]),
            created_at=datetime.fromisoformat(row["created_at"]) if row["created_at"] else datetime.utcnow(),
            completed_at=datetime.fromisoformat(row["completed_at"]) if row["completed_at"] else None,
            parameters=parameters,
            output_format=ReportFormat(row["output_format"]) if row["output_format"] else ReportFormat.HTML,
            file_path=f"/api/reports/{row['id']}/download" if row.get("has_artifact") else None,
            file_size=row["file_size"],
            error=("Report generation failed." if row["error"] and not scoped else row["error"]),
            metadata=self._parse_jsonb(row.get("metadata"), {}) if scoped else {},
        )

    def _row_to_template(self, row: Dict[str, Any]) -> ReportTemplate:
        """Convert database row to ReportTemplate object."""
        return ReportTemplate(
            id=row["id"],
            name=row["name"],
            report_type=ReportType(row["report_type"]),
            description=row["description"] or "",
            parameters_schema=self._parse_jsonb(row.get("parameters_schema"), {}),
            default_format=ReportFormat(row["default_format"]) if row["default_format"] else ReportFormat.HTML,
            template_content=row["template_content"] or "",
            created_at=datetime.fromisoformat(row["created_at"]) if row["created_at"] else datetime.utcnow(),
            updated_at=datetime.fromisoformat(row["updated_at"]) if row["updated_at"] else datetime.utcnow(),
            metadata=self._parse_jsonb(row.get("metadata"), {}),
        )

    def _row_to_schedule(self, row: Dict[str, Any]) -> ReportSchedule:
        """Convert database row to ReportSchedule object."""
        return ReportSchedule(
            id=row["id"],
            template_id=row["template_id"],
            cron_expression=row["cron_expression"],
            enabled=bool(row["enabled"]),
            last_run=datetime.fromisoformat(row["last_run"]) if row["last_run"] else None,
            next_run=datetime.fromisoformat(row["next_run"]) if row["next_run"] else None,
            parameters=self._parse_jsonb(row.get("parameters"), {}),
            output_format=ReportFormat(row["output_format"]) if row["output_format"] else ReportFormat.HTML,
            retention_days=row["retention_days"] or 30,
            email_recipients=self._parse_jsonb(row.get("email_recipients"), []),
            metadata=self._parse_jsonb(row.get("metadata"), {}),
        )
