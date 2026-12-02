"""
Projects Shard - Main Shard Implementation

Project workspace management for ArkhamFrame - organize documents,
entities, and analyses into collaborative workspaces.

Supports:
- Project-scoped vector collections for data isolation
- Per-project embedding model configuration
- Automatic collection creation/deletion on project lifecycle
"""

import logging
from datetime import datetime
from typing import Any, Dict, List, Optional
from uuid import uuid4

from arkham_frame import ArkhamShard

from .models import (
    Project,
    ProjectActivity,
    ProjectDocument,
    ProjectFilter,
    ProjectMember,
    ProjectRole,
    ProjectStatistics,
    ProjectStatus,
)

logger = logging.getLogger(__name__)


# Known embedding models with their dimensions
# LOCAL models - run on your machine, no API required
LOCAL_EMBEDDING_MODELS = {
    "all-MiniLM-L6-v2": {
        "dimensions": 384,
        "description": "Fast, lightweight (384D)",
        "is_cloud": False,
    },
    "BAAI/bge-m3": {
        "dimensions": 1024,
        "description": "High quality, multilingual (1024D)",
        "is_cloud": False,
    },
    "all-mpnet-base-v2": {
        "dimensions": 768,
        "description": "Balanced quality (768D)",
        "is_cloud": False,
    },
    "paraphrase-MiniLM-L6-v2": {
        "dimensions": 384,
        "description": "Paraphrase optimized (384D)",
        "is_cloud": False,
    },
}

# CLOUD models - require API key, data sent to external service
CLOUD_EMBEDDING_MODELS = {
    "text-embedding-3-small": {
        "dimensions": 1536,
        "description": "[CLOUD API] OpenAI - High quality (1536D)",
        "is_cloud": True,
        "requires_api_key": True,
        "warning": "Data sent to OpenAI API. Requires OPENAI_API_KEY.",
    },
}

# Combined for backwards compatibility
KNOWN_EMBEDDING_MODELS = {**LOCAL_EMBEDDING_MODELS, **CLOUD_EMBEDDING_MODELS}

# Default embedding model for new projects (always local)
DEFAULT_EMBEDDING_MODEL = "all-MiniLM-L6-v2"


class ProjectsShard(ArkhamShard):
    """
    Projects Shard - Manages project workspaces.

    This shard provides:
    - Project creation and management
    - Document grouping and association
    - Member management with role-based access
    - Activity tracking and logging
    - Project templates and statistics
    """

    name = "projects"
    version = "0.1.0"
    description = "Project workspace management for organizing documents, entities, and analyses"

    def __init__(self):
        super().__init__()  # Auto-loads manifest from shard.yaml
        self.frame = None
        self._db = None
        self._events = None
        self._storage = None
        self._vectors = None
        self._initialized = False

    async def initialize(self, frame) -> None:
        """Initialize shard with frame services."""
        self.frame = frame
        self._db = frame.database
        self._events = frame.events
        self._storage = getattr(frame, "storage", None)
        self._vectors = frame.get_service("vectors")

        # Frame and the shard use the same row and document associations.
        self._projects = frame.projects

        # Subscribe to events
        await self._subscribe_to_events()

        # Register self in app state for API access
        if hasattr(frame, "app") and frame.app:
            frame.app.state.projects_shard = self

        self._initialized = True
        logger.info(f"ProjectsShard initialized (v{self.version})")
        if self._vectors:
            logger.info("Vector service available for project-scoped collections")

    async def shutdown(self) -> None:
        """Clean shutdown of shard."""
        if self._events:
            await self._events.unsubscribe("document.created", self._on_document_created)
            await self._events.unsubscribe("entity.created", self._on_entity_created)

        self._initialized = False
        logger.info("ProjectsShard shutdown complete")

    def get_routes(self):
        """Return FastAPI router for this shard."""
        from .api import router
        return router

    # === Event Subscriptions ===

    async def _subscribe_to_events(self) -> None:
        """Subscribe to relevant events from other shards."""
        if not self._events:
            logger.warning("Events service not available")
            return

        await self._events.subscribe("document.created", self._on_document_created)
        await self._events.subscribe("entity.created", self._on_entity_created)

    async def _on_document_created(self, event: Dict[str, Any]) -> None:
        """Handle document.created event - auto-associate with active project."""
        document_id = event.get("payload", {}).get("document_id")
        if not document_id:
            return

        # Check for active project context in event metadata
        project_id = event.get("metadata", {}).get("project_id")
        if project_id:
            logger.info(f"Auto-associating document {document_id} with project {project_id}")
            # Would add document to project here in real implementation

    async def _on_entity_created(self, event: Dict[str, Any]) -> None:
        """Handle entity.created event - track in project context."""
        entity_id = event.get("payload", {}).get("entity_id")
        project_id = event.get("metadata", {}).get("project_id")
        if entity_id and project_id:
            logger.debug(f"Entity {entity_id} created in project {project_id} context")

    # === Vector Collection Management ===

    def get_collection_names(self, project_id: str) -> Dict[str, str]:
        """
        Get the collection names for a project.

        Returns:
            Dict with 'documents', 'chunks', 'entities' keys mapping to collection names
        """
        return {
            "documents": f"project_{project_id}_documents",
            "chunks": f"project_{project_id}_chunks",
            "entities": f"project_{project_id}_entities",
        }

    async def create_project_collections(
        self,
        project_id: str,
        embedding_model: str = DEFAULT_EMBEDDING_MODEL,
    ) -> Dict[str, bool]:
        """
        Create vector collections for a project.

        Args:
            project_id: Project ID
            embedding_model: Embedding model to use (determines vector dimensions)

        Returns:
            Dict mapping collection type to creation success
        """
        if not self._vectors:
            logger.warning("Vector service not available, skipping collection creation")
            return {}

        # Get dimensions for the embedding model
        model_info = KNOWN_EMBEDDING_MODELS.get(embedding_model)
        if model_info:
            dimensions = model_info["dimensions"]
        else:
            # Unknown model - use default dimensions
            dimensions = 384
            logger.warning(f"Unknown embedding model '{embedding_model}', using default dimensions: {dimensions}")

        collection_names = self.get_collection_names(project_id)
        results = {}

        for coll_type, coll_name in collection_names.items():
            try:
                await self._vectors.create_collection(
                    name=coll_name,
                    vector_size=dimensions,
                )
                results[coll_type] = True
                logger.info(f"Created collection '{coll_name}' ({dimensions}D) for project {project_id}")
            except Exception as e:
                # Collection may already exist
                if "already exists" in str(e).lower():
                    results[coll_type] = True
                    logger.debug(f"Collection '{coll_name}' already exists")
                else:
                    results[coll_type] = False
                    logger.error(f"Failed to create collection '{coll_name}': {e}")

        return results

    async def delete_project_collections(self, project_id: str) -> Dict[str, bool]:
        """
        Delete all vector collections for a project.

        Args:
            project_id: Project ID

        Returns:
            Dict mapping collection type to deletion success
        """
        if not self._vectors:
            return {}

        collection_names = self.get_collection_names(project_id)
        results = {}

        for coll_type, coll_name in collection_names.items():
            try:
                await self._vectors.delete_collection(coll_name)
                results[coll_type] = True
                logger.info(f"Deleted collection '{coll_name}' for project {project_id}")
            except Exception as e:
                # Collection may not exist
                if "not found" in str(e).lower() or "does not exist" in str(e).lower():
                    results[coll_type] = True
                else:
                    results[coll_type] = False
                    logger.error(f"Failed to delete collection '{coll_name}': {e}")

        return results

    async def get_project_collection_stats(self, project_id: str) -> Dict[str, Any]:
        """
        Get statistics for a project's vector collections.

        Returns:
            Dict with collection stats (vector counts, dimensions, etc.)
        """
        if not self._vectors:
            return {"available": False}

        collection_names = self.get_collection_names(project_id)
        stats = {"available": True, "collections": {}}

        for coll_type, coll_name in collection_names.items():
            try:
                info = await self._vectors.get_collection(coll_name)
                if info:
                    stats["collections"][coll_type] = {
                        "name": coll_name,
                        "vector_count": info.points_count,
                        "dimensions": info.vector_size,
                        "status": info.status,
                    }
                else:
                    stats["collections"][coll_type] = {"name": coll_name, "exists": False}
            except Exception as e:
                stats["collections"][coll_type] = {"name": coll_name, "error": str(e)}

        return stats

    async def update_project_embedding_model(
        self,
        project_id: str,
        new_model: str,
        wipe_collections: bool = False,
    ) -> Dict[str, Any]:
        """
        Update the embedding model for a project.

        If the new model has different dimensions, collections must be wiped.

        Args:
            project_id: Project ID
            new_model: New embedding model name
            wipe_collections: If True, wipe and recreate collections

        Returns:
            Result dict with success status and details
        """
        project = await self.get_project(project_id)
        if not project:
            return {"success": False, "error": "Project not found"}

        current_model = project.settings.get("embedding_model", DEFAULT_EMBEDDING_MODEL)
        current_dims = KNOWN_EMBEDDING_MODELS.get(current_model, {}).get("dimensions", 384)
        new_dims = KNOWN_EMBEDDING_MODELS.get(new_model, {}).get("dimensions", 384)

        # Check if dimensions differ
        requires_wipe = current_dims != new_dims

        if requires_wipe and not wipe_collections:
            return {
                "success": False,
                "requires_wipe": True,
                "message": f"Model change ({current_model} -> {new_model}) requires wiping collections ({current_dims}D -> {new_dims}D)",
                "current_model": current_model,
                "current_dimensions": current_dims,
                "new_model": new_model,
                "new_dimensions": new_dims,
            }

        # Update project settings
        project.settings["embedding_model"] = new_model
        project.settings["embedding_dimensions"] = new_dims
        await self._save_project(project)

        # If wiping, recreate collections
        wiped = False
        if requires_wipe and wipe_collections:
            await self.delete_project_collections(project_id)
            await self.create_project_collections(project_id, new_model)
            wiped = True

        # Log activity
        await self._log_activity(
            project_id=project_id,
            action="embedding_model_changed",
            actor_id="system",
            target_type="settings",
            target_id="embedding_model",
            details={
                "previous_model": current_model,
                "new_model": new_model,
                "wiped": wiped,
            },
        )

        return {
            "success": True,
            "previous_model": current_model,
            "new_model": new_model,
            "wiped": wiped,
        }

    # === Public API Methods ===

    async def create_project(
        self,
        name: str,
        description: str = "",
        owner_id: str = "system",
        status: ProjectStatus = ProjectStatus.ACTIVE,
        settings: Optional[Dict[str, Any]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        embedding_model: Optional[str] = None,
        create_collections: bool = True,
    ) -> Project:
        """
        Create a new project.

        Args:
            name: Project name
            description: Project description
            owner_id: Owner user ID
            status: Initial status
            settings: Custom settings dict
            metadata: Custom metadata dict
            embedding_model: Embedding model for this project (default: all-MiniLM-L6-v2)
            create_collections: Whether to create vector collections for this project

        Returns:
            Created Project object
        """
        model = embedding_model or DEFAULT_EMBEDDING_MODEL
        project_settings = {
            **(settings or {}),
            "owner_id": owner_id, "status": status.value,
            "embedding_model": model,
            "embedding_dimensions": KNOWN_EMBEDDING_MODELS.get(model, {}).get("dimensions", 384),
        }
        created = await self._projects.create_project(name, description, project_settings, metadata)
        project = self._from_frame(created)
        project_id = project.id

        # Create vector collections for this project
        if create_collections and self._vectors:
            collection_results = await self.create_project_collections(project_id, model)
            logger.info(f"Created collections for project {project_id}: {collection_results}")

        # Log activity
        await self._log_activity(
            project_id=project_id,
            action="created",
            actor_id=owner_id,
            target_type="project",
            target_id=project_id,
            details={"embedding_model": model},
        )

        # Emit event
        if self._events:
            await self._events.emit(
                "projects.project.created",
                {
                    "project_id": project_id,
                    "name": name,
                    "owner_id": owner_id,
                    "embedding_model": model,
                },
                source=self.name,
            )

        return project

    @staticmethod
    def _from_frame(record) -> Project:
        from dataclasses import asdict

        return Project(
            **asdict(record),
            status=ProjectStatus(record.settings.get("status", "active")),
            owner_id=record.settings.get("owner_id", "system"),
        )

    async def get_project(self, project_id: str) -> Optional[Project]:
        record = await self._projects.get_project(project_id)
        return self._from_frame(record) if record else None

    async def list_projects(
        self, filter: Optional[ProjectFilter] = None, limit: int = 50, offset: int = 0,
    ) -> List[Project]:
        criteria = filter or ProjectFilter()
        rows, _ = await self._projects.list_projects(
            limit=limit, offset=offset, search=criteria.search_text,
            status=criteria.status.value if criteria.status else None, owner_id=criteria.owner_id,
        )
        return [self._from_frame(row) for row in rows]

    async def update_project(
        self,
        project_id: str,
        name: Optional[str] = None,
        description: Optional[str] = None,
        status: Optional[ProjectStatus] = None,
        settings: Optional[Dict[str, Any]] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Optional[Project]:
        """Update a project."""
        project = await self.get_project(project_id)
        if not project:
            return None

        if name is not None:
            project.name = name
        if description is not None:
            project.description = description
        if status is not None:
            old_status = project.status
            project.status = status
            if old_status != status:
                await self._log_activity(
                    project_id=project_id,
                    action=f"status_changed_{status.value}",
                    actor_id="system",
                    details={"old_status": old_status.value, "new_status": status.value},
                )
        if settings is not None:
            project.settings = settings
        if metadata is not None:
            project.metadata = metadata

        project.updated_at = datetime.utcnow()
        await self._save_project(project)

        # Emit event
        if self._events:
            await self._events.emit(
                "projects.project.updated",
                {"project_id": project_id, "name": project.name},
                source=self.name,
            )

        return project

    async def delete_project(self, project_id: str, delete_collections: bool = True) -> bool:
        """
        Delete a project and optionally its vector collections.

        Args:
            project_id: Project ID to delete
            delete_collections: Whether to delete vector collections (default: True)

        Returns:
            True if successful
        """
        if not self._db:
            return False

        if not await self._projects.delete_project(project_id):
            return False

        # Remove vectors only after confirming ownership and deleting the project.
        if delete_collections and self._vectors:
            collection_results = await self.delete_project_collections(project_id)
            logger.info(f"Deleted collections for project {project_id}: {collection_results}")

        # Emit event
        if self._events:
            await self._events.emit(
                "projects.project.deleted",
                {"project_id": project_id, "collections_deleted": delete_collections},
                source=self.name,
            )

        return True

    async def add_document(
        self,
        project_id: str,
        document_id: str,
        added_by: str = "system",
    ) -> ProjectDocument:
        """Add a document to a project."""
        doc_id = document_id
        now = datetime.utcnow()

        project_doc = ProjectDocument(
            id=doc_id,
            project_id=project_id,
            document_id=document_id,
            added_at=now,
            added_by=added_by,
        )

        await self._save_project_document(project_doc)

        # Log activity
        await self._log_activity(
            project_id=project_id,
            action="document_added",
            actor_id=added_by,
            target_type="document",
            target_id=document_id,
        )

        # Emit event
        if self._events:
            await self._events.emit(
                "projects.document.added",
                {"project_id": project_id, "document_id": document_id},
                source=self.name,
            )

        return project_doc

    async def remove_document(
        self,
        project_id: str,
        document_id: str,
    ) -> bool:
        """Remove a document from a project."""
        if not self._db:
            return False

        removed = await self._db.execute_affected("""
            UPDATE arkham_frame.documents SET project_id=NULL, updated_at=CURRENT_TIMESTAMP
            WHERE project_id=? AND id=? AND tenant_id=?
        """, [project_id, document_id, self.get_tenant_id()])
        if not removed:
            return False


        # Emit event
        if self._events:
            await self._events.emit(
                "projects.document.removed",
                {"project_id": project_id, "document_id": document_id},
                source=self.name,
            )

        return True

    async def add_member(
        self,
        project_id: str,
        user_id: str,
        role: ProjectRole = ProjectRole.VIEWER,
        added_by: str = "system",
    ) -> ProjectMember:
        """Add a member to a project."""
        member_id = str(uuid4())
        now = datetime.utcnow()

        member = ProjectMember(
            id=member_id,
            project_id=project_id,
            user_id=user_id,
            role=role,
            added_at=now,
            added_by=added_by,
        )

        await self._save_project_member(member)

        # Log activity
        await self._log_activity(
            project_id=project_id,
            action="member_added",
            actor_id=added_by,
            target_type="member",
            target_id=user_id,
            details={"role": role.value},
        )

        # Emit event
        if self._events:
            await self._events.emit(
                "projects.member.added",
                {"project_id": project_id, "user_id": user_id, "role": role.value},
                source=self.name,
            )

        return member

    async def remove_member(
        self,
        project_id: str,
        user_id: str,
    ) -> bool:
        """Remove a member from a project."""
        if not self._db:
            return False

        if not await self.get_project(project_id):
            return False
        removed = await self._db.execute_affected(
            "DELETE FROM arkham_frame.project_members WHERE project_id=? AND user_id=?",
            [project_id, user_id],
        )
        if not removed:
            return False


        # Emit event
        if self._events:
            await self._events.emit(
                "projects.member.removed",
                {"project_id": project_id, "user_id": user_id},
                source=self.name,
            )

        return True

    async def get_activity(
        self,
        project_id: str,
        limit: int = 50,
        offset: int = 0,
    ) -> List[ProjectActivity]:
        """Get activity log for a project."""
        if not self._db:
            return []

        if not await self.get_project(project_id):
            return []
        rows = await self._db.fetch_all(
            "SELECT * FROM arkham_frame.project_activity WHERE project_id = ? ORDER BY timestamp DESC LIMIT ? OFFSET ?",
            [project_id, limit, offset],
        )
        return [ProjectActivity(**row) for row in rows]

    async def get_statistics(self) -> ProjectStatistics:
        """Get statistics about projects in the system."""
        if not self._db:
            return ProjectStatistics()

        from collections import Counter

        projects = await self.list_projects(limit=None)
        count = len(projects)
        activity = await self._db.fetch_one("""
            SELECT count(DISTINCT a.project_id) AS active,
                   count(*) FILTER (WHERE a.timestamp > now() - interval '7 days') AS recent
            FROM arkham_frame.project_activity a
            JOIN arkham_frame.projects p ON p.id=a.project_id WHERE p.tenant_id=?
        """, [self.get_tenant_id()])
        members = sum(p.member_count for p in projects)
        documents = sum(p.document_count for p in projects)
        return ProjectStatistics(
            total_projects=count,
            by_status=dict(Counter(p.status.value for p in projects)),
            by_owner=dict(Counter(p.owner_id for p in projects)),
            total_members=members, total_documents=documents,
            avg_members_per_project=members / count if count else 0,
            avg_documents_per_project=documents / count if count else 0,
            projects_with_activity=activity["active"], recent_activity_count=activity["recent"],
        )

    async def get_count(self, status: Optional[str] = None) -> int:
        _, total = await self._projects.list_projects(limit=0, status=status)
        return total

    async def _save_project(self, project: Project) -> None:
        await self._projects.update_project(
            project.id, name=project.name, description=project.description,
            settings={**project.settings, "owner_id": project.owner_id, "status": project.status.value},
            metadata=project.metadata,
        )

    async def list_members(self, project_id: str) -> List[ProjectMember]:
        rows = await self._db.fetch_all("""
            SELECT m.* FROM arkham_frame.project_members m
            JOIN arkham_frame.projects p ON p.id=m.project_id
            WHERE p.id=? AND p.tenant_id=? ORDER BY m.added_at
        """, [project_id, self.get_tenant_id()])
        return [ProjectMember(**{**row, "role": ProjectRole(row["role"])}) for row in rows]

    async def _save_project_member(self, member: ProjectMember) -> None:
        added = await self._db.execute_affected("""
            INSERT INTO arkham_frame.project_members (id, project_id, user_id, role, added_at, added_by)
            SELECT ?, p.id, u.id::text, ?, ?, ?
            FROM arkham_frame.projects p JOIN arkham_auth.users u ON p.tenant_id=u.tenant_id
            WHERE p.id=? AND p.tenant_id=? AND u.id::text=?
            ON CONFLICT (project_id, user_id) DO NOTHING
        """, (member.id, member.role.value, member.added_at, member.added_by,
              member.project_id, self.get_tenant_id(), member.user_id))
        if not added:
            raise ValueError("User unavailable or already a member")

    async def list_documents(self, project_id: str) -> List[ProjectDocument]:
        rows = await self._db.fetch_all("""
            SELECT d.id, d.project_id, d.id AS document_id,
                   coalesce(a.timestamp, d.created_at) AS added_at,
                   coalesce(a.actor_id, 'system') AS added_by
            FROM arkham_frame.documents d
            LEFT JOIN LATERAL (
                SELECT timestamp, actor_id FROM arkham_frame.project_activity
                WHERE target_id=d.id AND project_id=d.project_id AND action='document_added'
                ORDER BY timestamp DESC LIMIT 1
            ) a ON true
            WHERE d.project_id=? AND d.tenant_id=? ORDER BY d.created_at
        """, [project_id, self.get_tenant_id()])
        return [ProjectDocument(**row) for row in rows]

    async def _save_project_document(self, doc: ProjectDocument) -> None:
        updated = await self._db.execute_affected("""
            UPDATE arkham_frame.documents d SET project_id=p.id, updated_at=CURRENT_TIMESTAMP
            FROM (SELECT id, tenant_id FROM arkham_frame.projects
                  WHERE id=? AND tenant_id=? FOR KEY SHARE) p
            WHERE d.id=? AND d.tenant_id=p.tenant_id
        """, [doc.project_id, self.get_tenant_id(), doc.document_id])
        if not updated:
            raise ValueError("Document or project unavailable")

    async def _log_activity(
        self,
        project_id: str,
        action: str,
        actor_id: str,
        target_type: str = "project",
        target_id: str = "",
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Log an activity entry for a project."""
        if not self._db:
            return

        import json
        activity_id = str(uuid4())

        await self._db.execute("""
            INSERT INTO arkham_frame.project_activity (
                id, project_id, action, actor_id, target_type, target_id, timestamp, details
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            activity_id,
            project_id,
            action,
            actor_id,
            target_type,
            target_id,
            datetime.utcnow().isoformat(),
            json.dumps(details or {}),
        ))
