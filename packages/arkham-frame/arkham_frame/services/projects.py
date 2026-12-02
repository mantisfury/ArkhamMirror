"""
ProjectService - Full project management service.

Provides CRUD operations, settings management, and statistics for projects.
"""

from typing import Optional, List, Dict, Any, Tuple
from dataclasses import dataclass, field
from datetime import datetime
import logging
import uuid
import json
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from fastapi import HTTPException
from ..middleware.tenant import browser_project, get_current_tenant_id

logger = logging.getLogger(__name__)


class ProjectNotFoundError(Exception):
    """Project not found."""
    def __init__(self, project_id: str):
        self.project_id = project_id
        super().__init__(f"Project not found: {project_id}")


class ProjectExistsError(Exception):
    """Project already exists."""
    def __init__(self, name: str):
        self.name = name
        super().__init__(f"Project already exists: {name}")


class ProjectError(Exception):
    """General project operation error."""
    pass


@dataclass
class Project:
    """Project data model."""
    id: str
    name: str
    description: str
    created_at: datetime
    updated_at: datetime
    settings: Dict[str, Any] = field(default_factory=dict)
    metadata: Dict[str, Any] = field(default_factory=dict)
    document_count: int = 0
    member_count: int = 0


@dataclass
class ProjectStats:
    """Project statistics."""
    document_count: int = 0
    entity_count: int = 0
    total_pages: int = 0
    total_chunks: int = 0
    storage_bytes: int = 0
    pending_documents: int = 0
    completed_documents: int = 0
    failed_documents: int = 0


class ProjectService:
    """
    Full project management service.

    Provides:
    - CRUD operations for projects
    - Project settings management
    - Project statistics
    - Export/Import capabilities
    """

    # Frame schema for core tables
    SCHEMA = "arkham_frame"

    def __init__(self, db=None, storage=None, config=None):
        """
        Initialize ProjectService.

        Args:
            db: DatabaseService instance
            storage: StorageService instance
            config: ConfigService instance
        """
        self.db = db
        self.storage = storage
        self.config = config
        self._initialized = False

    async def initialize(self) -> None:
        """Initialize project service and create tables."""
        logger.info("Initializing ProjectService...")

        if self.db and await self.db.is_connected():
            await self._ensure_tables()
            self._initialized = True
            logger.info("ProjectService initialized")
        else:
            logger.warning("ProjectService: Database not available")

    async def _ensure_tables(self) -> None:
        """Ensure project tables exist."""
        if not self.db or not self.db._engine:
            return

        from sqlalchemy import text

        try:
            with self.db._engine.connect() as conn:
                # Create schema if not exists
                conn.execute(text(f"CREATE SCHEMA IF NOT EXISTS {self.SCHEMA}"))

                # Projects table
                conn.execute(text(f"""
                    CREATE TABLE IF NOT EXISTS {self.SCHEMA}.projects (
                        id VARCHAR(36) PRIMARY KEY,
                        name VARCHAR(255) NOT NULL,
                        description TEXT DEFAULT '',
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        settings JSONB DEFAULT '{{}}',
                        metadata JSONB DEFAULT '{{}}'
                    )
                """))

                # Legacy rows stay unassigned until an operator confirms ownership.
                conn.execute(text("""
                    ALTER TABLE arkham_frame.projects
                    ADD COLUMN IF NOT EXISTS tenant_id UUID,
                    ADD COLUMN IF NOT EXISTS selected BOOLEAN NOT NULL DEFAULT FALSE,
                    DROP CONSTRAINT IF EXISTS projects_name_key
                """))
                conn.execute(text("""
                    CREATE UNIQUE INDEX IF NOT EXISTS projects_org_name
                    ON arkham_frame.projects (tenant_id, name)
                """))
                conn.execute(text("""
                    CREATE UNIQUE INDEX IF NOT EXISTS projects_selected_org
                    ON arkham_frame.projects (tenant_id) WHERE selected
                """))
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS arkham_frame.project_members (
                        id VARCHAR(36) PRIMARY KEY,
                        project_id VARCHAR(36) NOT NULL REFERENCES arkham_frame.projects ON DELETE CASCADE,
                        user_id TEXT NOT NULL, role TEXT NOT NULL, added_by TEXT NOT NULL,
                        added_at TIMESTAMP NOT NULL, UNIQUE(project_id, user_id)
                    )
                """))
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS arkham_frame.project_activity (
                        id VARCHAR(36) PRIMARY KEY,
                        project_id VARCHAR(36) NOT NULL REFERENCES arkham_frame.projects ON DELETE CASCADE,
                        action TEXT NOT NULL, actor_id TEXT NOT NULL, target_type TEXT, target_id TEXT,
                        timestamp TIMESTAMP NOT NULL, details JSONB NOT NULL
                    )
                """))
                # Indexes
                conn.execute(text(f"""
                    CREATE INDEX IF NOT EXISTS idx_projects_name ON {self.SCHEMA}.projects(name)
                """))
                conn.execute(text(f"""
                    CREATE INDEX IF NOT EXISTS idx_projects_updated ON {self.SCHEMA}.projects(updated_at)
                """))

                conn.commit()
                logger.debug("Project tables created/verified")

        except Exception as e:
            logger.error(f"Failed to create project tables: {e}")
            raise ProjectError(f"Table creation failed: {e}")

    # =========================================================================
    # Project CRUD
    # =========================================================================

    SELECT_PROJECT = """
        SELECT p.*,
            (SELECT count(*) FROM arkham_frame.documents d
             WHERE d.project_id=p.id AND d.tenant_id=p.tenant_id) AS document_count,
            (SELECT count(*) FROM arkham_frame.project_members m
             WHERE m.project_id=p.id) AS member_count
        FROM arkham_frame.projects p WHERE p.tenant_id=:tenant
    """

    @staticmethod
    def _tenant() -> str:
        tenant = get_current_tenant_id()
        if tenant is None:
            raise ProjectError("A verified organization is required")
        return str(tenant)

    @property
    def active_project_id(self) -> Optional[str]:
        if not self._initialized or get_current_tenant_id() is None:
            return None
        selection = browser_project.get()
        if selection == "global":
            return None
        with self.db._engine.connect() as conn:
            if selection is not None:
                valid = conn.execute(text("""
                    SELECT id FROM arkham_frame.projects
                    WHERE tenant_id=:tenant AND id=:id
                      AND coalesce(settings->>'status', 'active') <> 'archived'
                """), {"tenant": self._tenant(), "id": selection}).scalar_one_or_none()
                if not valid:
                    raise HTTPException(409, "Case unavailable. Select a case or Global in this tab.")
                return valid
            return conn.execute(text("""
                SELECT id FROM arkham_frame.projects WHERE tenant_id=:tenant AND selected
            """), {"tenant": self._tenant()}).scalar_one_or_none()

    async def set_active_project(self, project_id: Optional[str]) -> bool:
        params = {"tenant": self._tenant(), "id": project_id}
        with self.db._engine.begin() as conn:
            # Serialize simultaneous switches for the same organization.
            conn.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:tenant, 0))"), params)
            if project_id is not None:
                found = conn.execute(text("""
                    SELECT id FROM arkham_frame.projects
                    WHERE tenant_id=:tenant AND id=:id
                      AND coalesce(settings->>'status', 'active') <> 'archived'
                    FOR UPDATE
                """), params).first()
                if not found:
                    return False
            if browser_project.get() is not None:
                # Confirm only this request. The shell saves the returned case
                # in this tab; other tabs and the API default stay unchanged.
                browser_project.set(project_id or "global")
                return True
            conn.execute(text("""
                UPDATE arkham_frame.projects SET selected=false WHERE tenant_id=:tenant AND selected
            """), params)
            if project_id is not None:
                conn.execute(text("""
                    UPDATE arkham_frame.projects SET selected=true WHERE tenant_id=:tenant AND id=:id
                """), params)
        return True

    async def create_project(
        self, name: str, description: str = "", settings: Optional[Dict[str, Any]] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Project:
        """Create an organization-owned project. Names are unique within an organization."""
        project_id = str(uuid.uuid4())
        now = datetime.utcnow()
        params = {
            "id": project_id, "tenant": self._tenant(), "name": name, "description": description,
            "now": now, "settings": json.dumps(settings or {}), "metadata": json.dumps(metadata or {}),
        }
        try:
            with self.db._engine.begin() as conn:
                conn.execute(text("""
                    INSERT INTO arkham_frame.projects
                        (id, tenant_id, name, description, created_at, updated_at, settings, metadata)
                    VALUES (:id, :tenant, :name, :description, :now, :now, :settings, :metadata)
                """), params)
                if self.storage:
                    await self.storage.get_project_path(project_id)
        except IntegrityError as error:
            if error.orig.pgcode == "23505":
                raise ProjectExistsError(name) from error
            raise
        return Project(project_id, name, description, now, now, settings or {}, metadata or {})

    async def get_project(self, project_id: str) -> Optional[Project]:
        with self.db._engine.connect() as conn:
            row = conn.execute(text(self.SELECT_PROJECT + " AND p.id=:id"),
                               {"tenant": self._tenant(), "id": project_id}).mappings().first()
            return self._row_to_project(row) if row else None

    async def get_project_by_name(self, name: str) -> Optional[Project]:
        with self.db._engine.connect() as conn:
            row = conn.execute(text(self.SELECT_PROJECT + " AND p.name=:name"),
                               {"tenant": self._tenant(), "name": name}).mappings().first()
            return self._row_to_project(row) if row else None

    async def selector_options(self) -> List[Dict[str, str]]:
        """Keep the selector independent of pagination and document counts."""
        with self.db._engine.connect() as conn:
            rows = conn.execute(text("""
                SELECT id, name FROM arkham_frame.projects WHERE tenant_id=:tenant
                AND coalesce(settings->>'status', 'active') <> 'archived'
                ORDER BY lower(name), id
            """), {"tenant": self._tenant()}).mappings()
            return [dict(row) for row in rows]

    async def list_projects(
        self, offset: int = 0, limit: int = 50, sort: str = "updated_at", order: str = "desc",
        *, status: Optional[str] = None, search: Optional[str] = None, owner_id: Optional[str] = None,
    ) -> Tuple[List[Project], int]:
        if sort not in {"name", "created_at", "updated_at"}:
            sort = "updated_at"
        order = "DESC" if order.lower() == "desc" else "ASC"
        filters = ""
        params = {"tenant": self._tenant(), "offset": offset, "limit": limit}
        if status:
            filters += " AND coalesce(p.settings->>'status', 'active')=:status"
            params["status"] = status
        if search:
            filters += " AND (p.name ILIKE :search OR p.description ILIKE :search)"
            params["search"] = f"%{search}%"
        if owner_id:
            filters += " AND coalesce(p.settings->>'owner_id', 'system')=:owner"
            params["owner"] = owner_id

        with self.db._engine.connect() as conn:
            total = conn.execute(text(
                "SELECT count(*) FROM arkham_frame.projects p WHERE p.tenant_id=:tenant" + filters
            ), params).scalar_one()
            query = self.SELECT_PROJECT + filters + f" ORDER BY p.{sort} {order}, p.id OFFSET :offset LIMIT :limit"
            rows = conn.execute(text(query), params).mappings()
            return [self._row_to_project(row) for row in rows], total

    async def update_project(
        self, project_id: str, name: Optional[str] = None, description: Optional[str] = None,
        settings: Optional[Dict[str, Any]] = None, metadata: Optional[Dict[str, Any]] = None,
    ) -> Optional[Project]:
        params = {
            "tenant": self._tenant(), "id": project_id, "name": name, "description": description,
            "settings": json.dumps(settings or {}), "archiving": (settings or {}).get("status") == "archived",
            "metadata": json.dumps(metadata) if metadata is not None else None,
        }
        try:
            with self.db._engine.begin() as conn:
                conn.execute(text("""
                    UPDATE arkham_frame.projects
                    SET name=coalesce(:name, name), description=coalesce(:description, description),
                        settings=settings || CAST(:settings AS jsonb),
                        metadata=coalesce(CAST(:metadata AS jsonb), metadata),
                        selected=selected AND NOT :archiving, updated_at=CURRENT_TIMESTAMP
                    WHERE tenant_id=:tenant AND id=:id
                """), params)
        except IntegrityError as error:
            if error.orig.pgcode == "23505":
                raise ProjectExistsError(name) from error
            raise
        return await self.get_project(project_id)

    async def delete_project(self, project_id: str, cascade: bool = False) -> bool:
        params = {"tenant": self._tenant(), "id": project_id}
        with self.db._engine.begin() as conn:
            deleted = conn.execute(text("""
                DELETE FROM arkham_frame.projects WHERE tenant_id=:tenant AND id=:id
            """), params)
            if not deleted.rowcount:
                return False
            action = "DELETE FROM arkham_frame.documents" if cascade else "UPDATE arkham_frame.documents SET project_id=NULL"
            conn.execute(text(action + " WHERE tenant_id=:tenant AND project_id=:id"), params)
        return True

    # =========================================================================
    # Project Settings
    # =========================================================================

    async def get_setting(self, project_id: str, key: str) -> Any:
        """
        Get a project setting.

        Args:
            project_id: Project ID
            key: Setting key (supports dot notation: "category.key")

        Returns:
            Setting value or None if not found
        """
        project = await self.get_project(project_id)
        if not project:
            return None

        # Support dot notation
        keys = key.split(".")
        value = project.settings

        for k in keys:
            if isinstance(value, dict) and k in value:
                value = value[k]
            else:
                return None

        return value

    async def set_setting(self, project_id: str, key: str, value: Any) -> bool:
        """
        Set a project setting.

        Args:
            project_id: Project ID
            key: Setting key (supports dot notation)
            value: Setting value

        Returns:
            True if successful
        """
        project = await self.get_project(project_id)
        if not project:
            return False

        # Build nested settings update
        keys = key.split(".")
        settings = project.settings.copy()

        # Navigate to nested location
        current = settings
        for k in keys[:-1]:
            if k not in current:
                current[k] = {}
            current = current[k]

        current[keys[-1]] = value

        # Update project
        updated = await self.update_project(project_id, settings=settings)
        return updated is not None

    async def delete_setting(self, project_id: str, key: str) -> bool:
        """
        Delete a project setting.

        Args:
            project_id: Project ID
            key: Setting key to delete

        Returns:
            True if successful
        """
        project = await self.get_project(project_id)
        if not project:
            return False

        keys = key.split(".")
        settings = project.settings.copy()

        # Navigate to parent
        current = settings
        for k in keys[:-1]:
            if k not in current:
                return True  # Key doesn't exist
            current = current[k]

        # Delete key
        if keys[-1] in current:
            del current[keys[-1]]

        updated = await self.update_project(project_id, settings=settings)
        return updated is not None

    # =========================================================================
    # Project Statistics
    # =========================================================================

    async def get_stats(self, project_id: str) -> ProjectStats:
        """
        Get statistics for a project.

        Args:
            project_id: Project ID

        Returns:
            ProjectStats with counts and sizes
        """
        if not self.db or not self.db._engine:
            return ProjectStats()

        from sqlalchemy import text

        if not await self.get_project(project_id):
            raise ProjectNotFoundError(project_id)
        stats = ProjectStats()

        try:
            with self.db._engine.connect() as conn:
                # Document counts by status
                result = conn.execute(
                    text(f"""
                        SELECT status, COUNT(*) as count, SUM(file_size) as size, SUM(page_count) as pages
                        FROM {self.SCHEMA}.documents
                        WHERE project_id = :project_id AND tenant_id=:tenant
                        GROUP BY status
                    """),
                    {"project_id": project_id, "tenant": self._tenant()},
                )

                for row in result.fetchall():
                    status = row[0]
                    count = row[1] or 0
                    size = row[2] or 0
                    pages = row[3] or 0

                    stats.document_count += count
                    stats.storage_bytes += size
                    stats.total_pages += pages

                    if status in ("processed", "parsed", "embedded", "completed"):
                        stats.completed_documents += count
                    elif status in ("pending", "uploaded", "processing"):
                        stats.pending_documents += count
                    elif status == "failed":
                        stats.failed_documents = count

                # Chunk count
                result = conn.execute(
                    text(f"""
                        SELECT COUNT(*) FROM {self.SCHEMA}.chunks c
                        JOIN {self.SCHEMA}.documents d ON c.document_id = d.id
                        WHERE d.project_id = :project_id AND d.tenant_id=:tenant
                    """),
                    {"project_id": project_id, "tenant": self._tenant()},
                )
                stats.total_chunks = result.scalar() or 0

                if conn.execute(text("SELECT to_regclass('arkham_frame.entities')")).scalar():
                    result = conn.execute(
                        text(f"""
                            SELECT COUNT(*) FROM {self.SCHEMA}.entities e
                            JOIN {self.SCHEMA}.documents d ON e.document_id = d.id
                            WHERE d.project_id = :project_id AND d.tenant_id=:tenant
                        """),
                        {"project_id": project_id, "tenant": self._tenant()},
                    )
                    stats.entity_count = result.scalar() or 0

        except Exception as e:
            raise ProjectError("Cannot load project statistics") from e

        return stats

    # =========================================================================
    # Project Count
    # =========================================================================

    async def get_project_count(self) -> int:
        """Get total number of projects."""
        if not self.db or not self.db._engine:
            return 0

        from sqlalchemy import text

        try:
            with self.db._engine.connect() as conn:
                result = conn.execute(
                    text(f"SELECT COUNT(*) FROM {self.SCHEMA}.projects WHERE tenant_id=:tenant"), {"tenant": self._tenant()},
                )
                return result.scalar() or 0

        except Exception as e:
            logger.error(f"Failed to get project count: {e}")
            return 0

    # =========================================================================
    # Export/Import (Placeholder)
    # =========================================================================

    async def export_project(self, project_id: str, format: str = "zip") -> bytes:
        """
        Export a project and its data.

        Args:
            project_id: Project ID
            format: Export format (zip)

        Returns:
            Exported data as bytes
        """
        # TODO: Implement full export
        project = await self.get_project(project_id)
        if not project:
            raise ProjectNotFoundError(project_id)

        # Basic JSON export for now
        export_data = {
            "project": {
                "id": project.id,
                "name": project.name,
                "description": project.description,
                "settings": project.settings,
                "metadata": project.metadata,
            },
            "exported_at": datetime.utcnow().isoformat(),
            "version": "1.0",
        }

        return json.dumps(export_data, indent=2).encode()

    async def import_project(self, data: bytes, name: Optional[str] = None) -> Project:
        """
        Import a project from exported data.

        Args:
            data: Exported project data
            name: Override project name

        Returns:
            Imported Project
        """
        # TODO: Implement full import
        import_data = json.loads(data.decode())

        project_data = import_data.get("project", {})
        project_name = name or project_data.get("name", f"Imported-{uuid.uuid4().hex[:8]}")

        return await self.create_project(
            name=project_name,
            description=project_data.get("description", ""),
            settings=project_data.get("settings", {}),
        )

    # =========================================================================
    # Helper Methods
    # =========================================================================

    def _row_to_project(self, row: Dict) -> Project:
        """Convert database row to Project object."""
        settings = row.get("settings", {})
        if isinstance(settings, str):
            settings = json.loads(settings)

        metadata = row.get("metadata", {})
        if isinstance(metadata, str):
            metadata = json.loads(metadata)

        return Project(
            id=row["id"],
            name=row["name"],
            description=row.get("description", ""),
            created_at=row.get("created_at", datetime.utcnow()),
            updated_at=row.get("updated_at", datetime.utcnow()),
            settings=settings,
            metadata=metadata,
            document_count=row["document_count"],
            member_count=row["member_count"],
        )
