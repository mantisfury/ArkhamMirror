"""Entities Shard - Entity Browser and Management."""

import asyncio
import json
from uuid import NAMESPACE_URL, uuid4, uuid5
from sqlalchemy import text
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

from arkham_frame.shard_interface import ArkhamShard

from .api import init_api, router
from .models import Entity, EntityType

logger = logging.getLogger(__name__)


class EntitiesShard(ArkhamShard):
    """
    Entity browser and management shard for ArkhamFrame.

    Provides comprehensive entity management including:
    - Entity browsing with type filtering
    - Entity detail views with mention tracking
    - Duplicate entity merging
    - Entity relationship management
    - Canonical entity resolution

    Handles:
    - Entity CRUD operations
    - Merge duplicate entities into canonical form
    - Create and manage relationships between entities
    - Track entity mentions across documents
    - Integration with parse shard for new entities

    Events Published:
        - entities.entity.viewed
        - entities.entity.merged
        - entities.entity.edited
        - entities.relationship.created
        - entities.relationship.deleted

    Events Subscribed:
        - parse.entity.created (from parse shard)
        - parse.entity.updated
    """

    name = "entities"
    version = "0.1.0"
    description = "Entity browser with merge/link/edit capabilities for entity resolution workflow"

    def __init__(self):
        super().__init__()  # Auto-loads manifest from shard.yaml
        self._frame = None
        self._db = None
        self._event_bus = None
        self._vectors_service = None
        self._entity_service = None

        # Cache for entities

    async def initialize(self, frame) -> None:
        """
        Initialize the Entities shard with Frame services.

        Args:
            frame: The ArkhamFrame instance
        """
        self._frame = frame

        logger.info("Initializing Entities Shard...")

        # Get required services
        self._db = frame.get_service("database")
        self._event_bus = frame.get_service("events")

        if not self._db:
            raise RuntimeError("Entities Shard: Database service required")

        # Get optional services
        self._vectors_service = frame.get_service("vectors")
        self._entity_service = frame.get_service("entities")

        if not self._vectors_service:
            logger.warning("Vectors service not available - merge suggestions disabled")

        if not self._entity_service:
            logger.warning("EntityService not available - entity management disabled")
        else:
            logger.info("Using Frame's EntityService for entity management")

        # Create database schema
        await self._create_schema()

        # Subscribe to events from parse shard
        if self._event_bus:
            await self._event_bus.subscribe("parse.entity.extracted", self._on_entity_extracted)
            await self._event_bus.subscribe("parse.relationships.extracted", self._on_relationships_extracted)
            logger.info("Subscribed to parse shard entity events")

        # Initialize API with our services
        init_api(
            db=self._db,
            event_bus=self._event_bus,
            vectors_service=self._vectors_service,
            entity_service=self._entity_service,
        )

        # Register self in app state for API access
        if hasattr(frame, "app") and frame.app:
            frame.app.state.entities_shard = self

        logger.info("Entities Shard initialized")

    async def shutdown(self) -> None:
        """Clean up shard resources."""
        logger.info("Shutting down Entities Shard...")

        # Unsubscribe from events
        if self._event_bus:
            await self._event_bus.unsubscribe("parse.entity.extracted", self._on_entity_extracted)
            await self._event_bus.unsubscribe("parse.relationships.extracted", self._on_relationships_extracted)

        # Clear caches

        # Clear service references
        self._db = None
        self._event_bus = None
        self._vectors_service = None
        self._entity_service = None

        logger.info("Entities Shard shutdown complete")

    def get_routes(self):
        """Return FastAPI router for this shard."""
        return router

    async def _create_schema(self) -> None:
        """
        Create database schema for entities.

        Creates:
        - entities table (entity records)
        - mentions table (entity mentions in documents)
        - relationships table (entity-to-entity relationships)
        """
        if not self._db:
            return

        # Create entities table
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS arkham_entities (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                canonical_id TEXT,
                aliases JSONB DEFAULT '[]',
                metadata JSONB DEFAULT '{}',
                mention_count INTEGER DEFAULT 0,
                document_ids JSONB DEFAULT '[]',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Create mentions table
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS arkham_entity_mentions (
                id TEXT PRIMARY KEY,
                entity_id TEXT NOT NULL,
                document_id TEXT NOT NULL,
                mention_text TEXT NOT NULL,
                confidence FLOAT DEFAULT 1.0,
                start_offset INTEGER DEFAULT 0,
                end_offset INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        await self._db.execute("ALTER TABLE arkham_entity_mentions ADD COLUMN IF NOT EXISTS page_number INTEGER")

        # Create relationships table
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS arkham_entity_relationships (
                id TEXT PRIMARY KEY,
                source_id TEXT NOT NULL,
                target_id TEXT NOT NULL,
                relationship_type TEXT NOT NULL,
                confidence FLOAT DEFAULT 1.0,
                metadata JSONB DEFAULT '{}',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Create indexes for performance
        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_entities_type
            ON arkham_entities(entity_type)
        """)

        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_entities_name
            ON arkham_entities(name)
        """)

        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_entities_canonical
            ON arkham_entities(canonical_id)
        """)

        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_entities_mention_count
            ON arkham_entities(mention_count DESC)
        """)

        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_mentions_entity
            ON arkham_entity_mentions(entity_id)
        """)

        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_mentions_document
            ON arkham_entity_mentions(document_id)
        """)

        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_relationships_source
            ON arkham_entity_relationships(source_id)
        """)

        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_relationships_target
            ON arkham_entity_relationships(target_id)
        """)

        # ===========================================
        # Multi-tenancy Migration
        # ===========================================
        await self._db.execute("""
            DO $$
            DECLARE
                tables_to_update TEXT[] := ARRAY[
                    'arkham_entities',
                    'arkham_entity_mentions',
                    'arkham_entity_relationships'
                ];
                tbl TEXT;
            BEGIN
                FOREACH tbl IN ARRAY tables_to_update LOOP
                    IF NOT EXISTS (
                        SELECT 1 FROM information_schema.columns
                        WHERE table_schema = current_schema()
                        AND table_name = tbl
                        AND column_name = 'tenant_id'
                    ) THEN
                        EXECUTE format('ALTER TABLE %I ADD COLUMN tenant_id UUID', tbl);
                    END IF;
                END LOOP;
            END $$;
        """)

        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_arkham_entities_tenant
            ON arkham_entities(tenant_id)
        """)
        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_arkham_entity_mentions_tenant
            ON arkham_entity_mentions(tenant_id)
        """)

        logger.info("Entities database schema created")

    def _parse_jsonb(self, value: Any, default: Any = None) -> Any:
        """Parse a JSONB field that may be str, dict, list, or None.

        PostgreSQL JSONB with SQLAlchemy may return:
        - Already parsed Python objects (dict, list, bool, int, float)
        - String that IS the value (when JSON string was stored)
        - String that needs parsing (raw JSON)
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
                return json.loads(value)
            except json.JSONDecodeError:
                # If it's not valid JSON, it's already the string value
                return value
        return default

    def _row_to_entity(self, row: Dict[str, Any]) -> Entity:
        """Convert database row to Entity object."""
        # Parse JSONB fields
        aliases = self._parse_jsonb(row.get("aliases"), [])
        metadata = self._parse_jsonb(row.get("metadata"), {})

        # Parse entity type
        entity_type_str = row.get("entity_type", "OTHER")
        try:
            entity_type = EntityType(entity_type_str)
        except ValueError:
            entity_type = EntityType.OTHER

        return Entity(
            id=row["id"],
            name=row["name"],
            entity_type=entity_type,
            canonical_id=row.get("canonical_id"),
            aliases=aliases,
            metadata=metadata,
            mention_count=row.get("mention_count", 0),
            created_at=row.get("created_at"),
            updated_at=row.get("updated_at"),
        )

    # --- Entity Filtering ---

    # Minimum requirements for valid entities
    _MIN_ENTITY_LENGTH = 2
    _MIN_WORD_LENGTH_FOR_SINGLE_WORD = 3
    _MAX_ENTITY_LENGTH = 200

    def _is_valid_entity(self, entity_text: str, entity_type: str) -> bool:
        """
        Filter out garbage/noise entities that don't provide analytical value.

        Filters entities like "1", "24/7", single characters, common words,
        pure punctuation, etc. that clutter analysis.

        Args:
            entity_text: The entity text to validate
            entity_type: The entity type (PERSON, ORG, etc.)

        Returns:
            True if entity should be kept, False if it should be filtered out
        """
        import re

        # Basic length checks
        if len(entity_text) < self._MIN_ENTITY_LENGTH:
            return False
        if len(entity_text) > self._MAX_ENTITY_LENGTH:
            return False

        # Normalize for pattern matching
        text_lower = entity_text.lower().strip()

        # Garbage patterns that indicate noise entities
        garbage_patterns = [
            r"^\d+$",  # Pure numbers: "1", "24", "100"
            r"^\d+/\d+$",  # Fractions/ratios: "24/7", "1/2"
            r"^\d+:\d+$",  # Times: "10:30", "24:00"
            r"^\d+[.,]\d+$",  # Decimals: "1.5", "3,000"
            r"^\d+%$",  # Percentages: "50%"
            r"^[$]\d+",  # Currency: "$100"
            r"^\d+[$]",  # Currency: "100$"
            r"^.{1,2}$",  # Single or double characters
            r"^\d+(st|nd|rd|th)$",  # Ordinals: "1st", "2nd"
        ]

        for pattern in garbage_patterns:
            if re.match(pattern, text_lower, re.IGNORECASE):
                logger.debug(f"Filtered entity '{entity_text}' - matched garbage pattern")
                return False

        # Common noise words to filter
        noise_words = {
            # Articles and conjunctions
            "the", "a", "an", "and", "or", "but", "if", "then",
            # Be verbs
            "is", "are", "was", "were", "be", "been", "being",
            # Pronouns
            "this", "that", "these", "those", "it", "its",
            "he", "she", "they", "we", "you", "i", "my", "your", "his", "her",
            # Question words
            "what", "which", "who", "whom", "whose", "when", "where", "why", "how",
            # Quantifiers
            "all", "any", "both", "each", "few", "more", "most", "other",
            "some", "such", "no", "nor", "not", "only",
            # Time words
            "today", "tomorrow", "yesterday", "now", "then", "soon", "later",
            "always", "never",
            # Days
            "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
            # Months (often extracted as entities incorrectly)
            "january", "february", "march", "april", "may", "june",
            "july", "august", "september", "october", "november", "december",
            # Ordinals
            "first", "second", "third", "fourth", "fifth",
            "sixth", "seventh", "eighth", "ninth", "tenth",
            # Common abbreviations
            "etc", "vs", "mr", "mrs", "ms", "dr", "jr", "sr", "inc", "llc", "ltd", "corp",
        }

        if text_lower in noise_words:
            logger.debug(f"Filtered entity '{entity_text}' - common noise word")
            return False

        # Single word entities need to be substantial
        words = entity_text.split()
        if len(words) == 1:
            # Single word must be at least N characters
            if len(entity_text) < self._MIN_WORD_LENGTH_FOR_SINGLE_WORD:
                logger.debug(f"Filtered entity '{entity_text}' - single word too short")
                return False
            # Single word shouldn't be all digits
            if entity_text.isdigit():
                logger.debug(f"Filtered entity '{entity_text}' - pure numeric")
                return False
            # Filter generic terms for specific entity types
            if entity_type in ("PERSON", "ORG", "GPE", "ORGANIZATION"):
                generic_terms = {
                    "company", "group", "team", "organization", "department",
                    "person", "individual", "someone", "anyone", "everyone",
                    "city", "town", "country", "state", "place", "location",
                    "office", "building", "center", "centre", "area", "region",
                }
                if text_lower in generic_terms:
                    logger.debug(f"Filtered entity '{entity_text}' - generic term for {entity_type}")
                    return False

        # Filter entities that are mostly punctuation or special characters
        alpha_count = sum(1 for c in entity_text if c.isalpha())
        if alpha_count == 0 or (alpha_count / len(entity_text)) < 0.5:
            logger.debug(f"Filtered entity '{entity_text}' - low alphabetic ratio")
            return False

        # Entity passes all filters
        return True

    # --- Event Handlers ---

    async def _on_entity_extracted(self, event: dict):
        payload = event.get("payload", event)
        if self._db and payload.get("document_id") and "entities" in payload:
            await asyncio.to_thread(self._store_extraction, payload, self._store_mentions)

    async def _on_relationships_extracted(self, event: dict):
        payload = event.get("payload", event)
        if self._db and payload.get("document_id") and "relationships" in payload:
            await asyncio.to_thread(self._store_extraction, payload, self._store_relationships)

    def _store_extraction(self, payload, store):
        """Attribute a worker result only to the recorded owner of its source file."""
        with self._db._engine.begin() as conn:
            document = str(payload["document_id"])
            owner = conn.execute(text("""
                SELECT tenant_id FROM arkham_frame.documents WHERE id = :id FOR SHARE
            """), {"id": document}).scalar()
            if owner is None:
                return
            for identity in (payload.get("tenant_id"), self.get_tenant_id_or_none()):
                if identity is not None and str(identity) != str(owner):
                    return
            params = {"tenant": str(owner), "document": document}
            # Serialize name matching across documents from the same organization.
            conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:tenant))"), params)
            store(conn, params, payload)

    def _store_mentions(self, conn, params, payload):
        affected = set()
        if payload.get("complete") is True:
            old = conn.execute(text("""
                DELETE FROM arkham_entity_mentions
                WHERE document_id = :document AND tenant_id = :tenant AND page_number IS NOT NULL
                RETURNING entity_id
            """), params)
            affected.update(old.scalars())

        for entry in payload["entities"]:
            name = entry.get("text", "").strip()
            kind = entry.get("entity_type", "OTHER")
            if not self._is_valid_entity(name, kind):
                continue
            args = {**params, "name": name, "kind": kind}
            entity = conn.execute(text("""
                SELECT COALESCE(canonical_id, id) FROM arkham_entities
                WHERE tenant_id = :tenant AND lower(name) = lower(:name) AND entity_type = :kind
                ORDER BY id LIMIT 1
            """), args).scalar()
            if not entity:
                entity = str(uuid4())
                conn.execute(text("""
                    INSERT INTO arkham_entities (id, tenant_id, name, entity_type)
                    VALUES (:entity, :tenant, :name, :kind)
                """), {**args, "entity": entity})
            start = entry.get("start_offset", 0)
            end = entry.get("end_offset", 0)
            page = entry.get("page_number") or 0
            identity = [params["tenant"], params["document"], page, start, end, name, kind]
            mention = str(uuid5(NAMESPACE_URL, json.dumps(identity)))
            conn.execute(text("""
                INSERT INTO arkham_entity_mentions
                    (id, tenant_id, entity_id, document_id, mention_text, confidence, start_offset, end_offset, page_number)
                SELECT :mention, :tenant, id, :document, :name, :confidence, :start, :end, :page
                FROM arkham_entities WHERE id = :entity AND tenant_id = :tenant
                ON CONFLICT (id) DO NOTHING
            """), {**args, "entity": entity, "mention": mention, "start": start, "end": end,
                   "page": page, "confidence": entry.get("confidence", 0.85)})
            affected.add(entity)
        for entity in affected:
            self._refresh_mentions(conn, params["tenant"], entity)

    @staticmethod
    def _refresh_mentions(conn, tenant, entity):
        conn.execute(text("""
            UPDATE arkham_entities SET
                (mention_count, document_ids) = (
                    SELECT count(*), COALESCE(jsonb_agg(DISTINCT document_id), '[]'::jsonb)
                    FROM arkham_entity_mentions WHERE entity_id = :entity AND tenant_id = :tenant
                ), updated_at = CURRENT_TIMESTAMP
            WHERE id = :entity AND tenant_id = :tenant
        """), {"entity": entity, "tenant": tenant})

    def _store_relationships(self, conn, params, payload):
        if payload.get("complete") is True:
            conn.execute(text("""
                DELETE FROM arkham_entity_relationships
                WHERE tenant_id = :tenant AND metadata->>'parser_document_id' = :document
            """), params)
        by_name = {}
        for row in conn.execute(text("""
            SELECT DISTINCT mention_text, entity_id FROM arkham_entity_mentions
            WHERE tenant_id = :tenant AND document_id = :document
        """), params):
            by_name.setdefault(row.mention_text.casefold(), set()).add(row.entity_id)
        for entry in payload["relationships"]:
            sources = by_name.get(entry.get("source_entity", "").strip().casefold(), set())
            targets = by_name.get(entry.get("target_entity", "").strip().casefold(), set())
            if len(sources) != 1 or len(targets) != 1 or sources == targets:
                continue
            source, target = next(iter(sources)), next(iter(targets))
            kind = entry.get("relation_type", "RELATED_TO")
            identity = [params["tenant"], params["document"], source, target, kind]
            metadata = {"document_id": params["document"], "parser_document_id": params["document"],
                        "evidence": entry.get("evidence_text")}
            conn.execute(text("""
                INSERT INTO arkham_entity_relationships
                    (id, tenant_id, source_id, target_id, relationship_type, confidence, metadata)
                VALUES (:id, :tenant, :source, :target, :kind, :confidence, :metadata)
                ON CONFLICT (id) DO NOTHING
            """), {**params, "id": str(uuid5(NAMESPACE_URL, json.dumps(identity))), "source": source,
                   "target": target, "kind": kind, "confidence": entry.get("confidence", 0.5),
                   "metadata": json.dumps(metadata)})

    # --- Public API for other shards (via Frame) ---

    async def list_entities(
        self,
        search: Optional[str] = None,
        entity_type: Optional[str] = None,
        limit: int = 20,
        offset: int = 0,
        show_merged: bool = False
    ) -> List[Entity]:
        """
        List entities with optional filtering.

        Queries from shard's arkham_entities table which has aggregated
        entity data with mention_count.

        Args:
            search: Search query for entity name
            entity_type: Filter by entity type
            limit: Maximum number of results
            offset: Number of results to skip
            show_merged: Include merged entities

        Returns:
            List of Entity objects
        """
        if not self._db:
            raise RuntimeError("Entities Shard not initialized")

        # Query from shard's arkham_entities table (has aggregated data with mention_count)
        query = "SELECT * FROM arkham_entities WHERE 1=1"
        params: Dict[str, Any] = {}

        query += " AND tenant_id = :tenant_id"
        params["tenant_id"] = str(self.get_tenant_id())

        # Filter out merged entities by default
        if not show_merged:
            query += " AND canonical_id IS NULL"

        # Filter by entity type
        if entity_type:
            query += " AND entity_type = :entity_type"
            params["entity_type"] = entity_type

        # Search by name
        if search:
            query += " AND name ILIKE :search"
            params["search"] = f"%{search}%"

        # Order and limit
        query += " ORDER BY mention_count DESC, name ASC"
        query += " LIMIT :limit OFFSET :offset"
        params["limit"] = limit
        params["offset"] = offset

        rows = await self._db.fetch_all(query, params)

        entities = [self._row_to_entity(row) for row in rows]

        return entities

    async def count_entities(
        self,
        search: Optional[str] = None,
        entity_type: Optional[str] = None,
        show_merged: bool = False
    ) -> int:
        """
        Count entities with optional filtering.

        Args:
            search: Search query for entity name
            entity_type: Filter by entity type
            show_merged: Include merged entities

        Returns:
            Total count of matching entities
        """
        if not self._db:
            raise RuntimeError("Entities Shard not initialized")

        query = "SELECT COUNT(*) as count FROM arkham_entities WHERE 1=1"
        params: Dict[str, Any] = {}

        query += " AND tenant_id = :tenant_id"
        params["tenant_id"] = str(self.get_tenant_id())

        # Filter out merged entities by default
        if not show_merged:
            query += " AND canonical_id IS NULL"

        # Filter by entity type
        if entity_type:
            query += " AND entity_type = :entity_type"
            params["entity_type"] = entity_type

        # Search by name
        if search:
            query += " AND name ILIKE :search"
            params["search"] = f"%{search}%"

        row = await self._db.fetch_one(query, params)
        return row["count"] if row else 0

    async def get_entity(self, entity_id: str) -> Optional[Entity]:
        """
        Public method to get an entity by ID.

        Args:
            entity_id: Entity ID

        Returns:
            Entity object or None if not found
        """
        if not self._db:
            raise RuntimeError("Entities Shard not initialized")

        # Build query with tenant filtering
        query = "SELECT * FROM arkham_entities WHERE id = :id"
        params: Dict[str, Any] = {"id": entity_id}

        query += " AND tenant_id = :tenant_id"
        params["tenant_id"] = str(self.get_tenant_id())

        row = await self._db.fetch_one(query, params)

        if row:
            entity = self._row_to_entity(row)
            return entity

        return None

    async def get_entity_mentions(self, entity_id: str) -> List[Dict[str, Any]]:
        """
        Public method to get all mentions for an entity.

        Args:
            entity_id: Entity ID

        Returns:
            List of mention dicts
        """
        if not self._db:
            raise RuntimeError("Entities Shard not initialized")

        # Build query with tenant filtering
        query = """
            SELECT * FROM arkham_entity_mentions
            WHERE entity_id = :entity_id
        """
        params: Dict[str, Any] = {"entity_id": entity_id}

        query += " AND tenant_id = :tenant_id"
        params["tenant_id"] = str(self.get_tenant_id())

        query += " ORDER BY created_at DESC"

        rows = await self._db.fetch_all(query, params)

        mentions = []
        for row in rows:
            mentions.append({
                "id": row["id"],
                "entity_id": row["entity_id"],
                "document_id": row["document_id"],
                "mention_text": row["mention_text"],
                "confidence": row.get("confidence", 1.0),
                "start_offset": row.get("start_offset", 0),
                "end_offset": row.get("end_offset", 0),
                "created_at": row.get("created_at").isoformat() if row.get("created_at") else None,
            })

        return mentions

    async def get_entities_for_document(self, document_id: str) -> List[Dict[str, Any]]:
        """
        Get all entities mentioned in a specific document.

        Args:
            document_id: Document ID to get entities for

        Returns:
            List of entity dicts with mention details
        """
        if not self._db:
            raise RuntimeError("Entities Shard not initialized")

        # Query entities that have mentions in this document
        query = """
            SELECT DISTINCT e.id, e.name, e.entity_type, e.canonical_id, e.aliases,
                   e.metadata, e.mention_count, e.created_at, e.updated_at,
                   em.mention_text, em.confidence, em.start_offset, em.end_offset
            FROM arkham_entities e
            INNER JOIN arkham_entity_mentions em ON e.id = em.entity_id AND e.tenant_id = em.tenant_id
            WHERE em.document_id = :document_id
        """
        params: Dict[str, Any] = {"document_id": document_id}

        query += " AND e.tenant_id = :tenant_id"
        params["tenant_id"] = str(self.get_tenant_id())

        query += " ORDER BY em.confidence DESC, e.name"

        rows = await self._db.fetch_all(query, params)

        # Group by entity, collecting all mentions
        entities_map: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            entity_id = row["id"]
            if entity_id not in entities_map:
                entities_map[entity_id] = {
                    "id": entity_id,
                    "name": row["name"],
                    "entity_type": row["entity_type"],
                    "canonical_id": row.get("canonical_id"),
                    "aliases": self._parse_jsonb(row.get("aliases"), []),
                    "metadata": self._parse_jsonb(row.get("metadata"), {}),
                    "mention_count": row.get("mention_count", 1),
                    "created_at": row.get("created_at").isoformat() if row.get("created_at") else None,
                    "updated_at": row.get("updated_at").isoformat() if row.get("updated_at") else None,
                    "mentions": [],
                }
            # Add this mention
            entities_map[entity_id]["mentions"].append({
                "text": row.get("mention_text", ""),
                "confidence": row.get("confidence", 1.0),
                "start_offset": row.get("start_offset"),
                "end_offset": row.get("end_offset"),
            })

        return list(entities_map.values())

    async def update_entity(self, entity_id: str, updates: dict) -> Optional[Entity]:
        params = {"id": entity_id, "tenant": str(self.get_tenant_id())}
        assignments = []
        for field in ("name", "entity_type", "metadata", "aliases"):
            if field in updates:
                value = updates[field]
                params[field] = json.dumps(value) if field in ("aliases", "metadata") else value
                assignments.append(f"{field} = :{field}")
        if assignments:
            await self._db.execute(
                "UPDATE arkham_entities SET " + ", ".join(assignments) +
                ", updated_at = NOW() WHERE tenant_id = :tenant AND id = :id",
                params,
            )
        return await self.get_entity(entity_id)

    async def delete_entity(self, entity_id: str) -> bool:
        params = {"id": entity_id, "tenant": str(self.get_tenant_id())}
        with self._db._engine.begin() as conn:
            conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:tenant))"), params)
            conn.execute(text("""
                DELETE FROM arkham_entity_relationships
                WHERE tenant_id = :tenant AND (source_id = :id OR target_id = :id)
            """), params)
            conn.execute(text("""
                DELETE FROM arkham_entity_mentions WHERE tenant_id = :tenant AND entity_id = :id
            """), params)
            conn.execute(text("""
                UPDATE arkham_entities SET canonical_id = NULL
                WHERE tenant_id = :tenant AND canonical_id = :id
            """), params)
            result = conn.execute(text("""
                DELETE FROM arkham_entities WHERE tenant_id = :tenant AND id = :id
            """), params)
            return result.rowcount == 1

    async def merge_entities(self, source_id: str, target_id: str) -> Dict[str, Any]:
        target = await self.merge_entity_group([source_id], target_id)
        return {"id": target.id, "name": target.name, "entity_type": target.entity_type.value,
                "mention_count": target.mention_count}

    async def merge_entity_group(self, entity_ids, canonical_id, canonical_name=None):
        """Merge one group atomically, so a missing source cannot leave a partial merge."""
        if not self._db:
            raise RuntimeError("Entities Shard not initialized")
        sources = sorted(set(entity_ids) - {canonical_id})
        params = {"tenant": str(self.get_tenant_id()), "target": canonical_id, "ids": sources + [canonical_id]}
        with self._db._engine.begin() as conn:
            conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:tenant))"), params)
            rows = conn.execute(text("""
                SELECT id, name, aliases, canonical_id FROM arkham_entities
                WHERE tenant_id = :tenant AND id = ANY(:ids) FOR UPDATE
            """), params).all()
            if len(rows) != len(params["ids"]):
                raise LookupError("Entity not found")
            if any(row.canonical_id and row.canonical_id != canonical_id for row in rows):
                raise ValueError("Choose an active canonical entity")
            target = next(row for row in rows if row.id == canonical_id)
            name = canonical_name or target.name
            aliases = {row.name for row in rows}
            for row in rows:
                aliases.update(self._parse_jsonb(row.aliases, []))
            aliases.discard(name)
            conn.execute(text("""
                UPDATE arkham_entities SET name = :name, aliases = :aliases
                WHERE tenant_id = :tenant AND id = :target
            """), {**params, "name": name, "aliases": json.dumps(sorted(aliases))})
            params["ids"] = sources
            conn.execute(text("""
                UPDATE arkham_entities SET canonical_id = :target, updated_at = NOW()
                WHERE tenant_id = :tenant AND (id = ANY(:ids) OR canonical_id = ANY(:ids))
            """), params)
            conn.execute(text("""
                UPDATE arkham_entity_mentions SET entity_id = :target
                WHERE tenant_id = :tenant AND entity_id = ANY(:ids)
            """), params)
            conn.execute(text("""
                UPDATE arkham_entity_relationships SET
                    source_id = CASE WHEN source_id = ANY(:ids) THEN :target ELSE source_id END,
                    target_id = CASE WHEN target_id = ANY(:ids) THEN :target ELSE target_id END
                WHERE tenant_id = :tenant AND (source_id = ANY(:ids) OR target_id = ANY(:ids))
            """), params)
            for entity in sources + [canonical_id]:
                self._refresh_mentions(conn, params["tenant"], entity)

        target = await self.get_entity(canonical_id)
        if self._event_bus:
            for source in sources:
                await self._event_bus.emit("entities.entity.merged", {
                    "source_id": source, "target_id": canonical_id, "mention_count": target.mention_count,
                }, source=self.name)
        return target

    async def delete_relationship(self, relationship_id):
        return await self._db.execute_affected(
            "DELETE FROM arkham_entity_relationships WHERE id = :id AND tenant_id = :tenant",
            {"id": relationship_id, "tenant": str(self.get_tenant_id())},
        ) == 1

    async def get_relationship_stats(self):
        rows = await self._db.fetch_all(
            """SELECT relationship_type, COUNT(*) AS total FROM arkham_entity_relationships
               WHERE tenant_id = :tenant GROUP BY relationship_type""",
            {"tenant": str(self.get_tenant_id())},
        )
        by_type = {row["relationship_type"]: row["total"] for row in rows}
        return {"total": sum(by_type.values()), "by_type": by_type}

    async def get_entity_stats(self) -> Dict[str, Any]:
        """
        Get entity statistics by type.

        Returns:
            Dict with counts by entity type
        """
        if not self._db:
            raise RuntimeError("Entities Shard not initialized")

        # Build query with tenant filtering
        query = """
            SELECT entity_type, COUNT(*) as count
            FROM arkham_entities
            WHERE canonical_id IS NULL
        """
        params: Dict[str, Any] = {}

        query += " AND tenant_id = :tenant_id"
        params["tenant_id"] = str(self.get_tenant_id())

        query += " GROUP BY entity_type ORDER BY count DESC"

        rows = await self._db.fetch_all(query, params)

        stats = {}
        total = 0
        for row in rows:
            entity_type = row["entity_type"]
            count = row["count"]
            stats[entity_type] = count
            total += count

        stats["TOTAL"] = total
        return stats

    async def create_relationship(
        self,
        source_id: str,
        target_id: str,
        relationship_type: str,
        confidence: float = 1.0,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Create a relationship between entities.

        Args:
            source_id: Source entity ID
            target_id: Target entity ID
            relationship_type: Type of relationship
            confidence: Confidence score (0.0-1.0)
            metadata: Additional relationship metadata

        Returns:
            Created relationship dict
        """
        if not self._db:
            raise RuntimeError("Entities Shard not initialized")

        import uuid
        relationship_id = str(uuid.uuid4())

        affected = await self._db.execute_affected(
            """
            INSERT INTO arkham_entity_relationships
            (id, tenant_id, source_id, target_id, relationship_type, confidence, metadata)
            SELECT :id, s.tenant_id, s.id, t.id, :relationship_type, :confidence, :metadata
            FROM arkham_entities s JOIN arkham_entities t ON t.tenant_id = s.tenant_id
            WHERE s.tenant_id = :tenant AND s.id = :source_id AND t.id = :target_id
            """,
            {
                "id": relationship_id,
                "tenant": str(self.get_tenant_id()),
                "source_id": source_id,
                "target_id": target_id,
                "relationship_type": relationship_type,
                "confidence": confidence,
                "metadata": json.dumps(metadata or {}),
            }
        )

        if not affected:
            raise LookupError("Entity not found")

        # Publish event
        if self._event_bus:
            await self._event_bus.emit("entities.relationship.created", {
                "relationship_id": relationship_id,
                "source_id": source_id,
                "target_id": target_id,
                "relationship_type": relationship_type,
            })

        return {
            "id": relationship_id,
            "created_at": datetime.utcnow().isoformat(),
            "source_id": source_id,
            "target_id": target_id,
            "relationship_type": relationship_type,
            "confidence": confidence,
            "metadata": metadata or {},
        }

    async def list_relationships(
        self,
        offset: int = 0,
        limit: int = 50,
        relationship_type: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        List all relationships with optional filtering.

        Args:
            offset: Number of results to skip
            limit: Maximum number of results
            relationship_type: Filter by relationship type

        Returns:
            List of relationship dicts
        """
        if not self._db:
            raise RuntimeError("Entities Shard not initialized")

        query = """
            SELECT r.*,
                   s.name as source_name, s.entity_type as source_type,
                   t.name as target_name, t.entity_type as target_type
            FROM arkham_entity_relationships r
            LEFT JOIN arkham_entities s ON r.source_id = s.id AND r.tenant_id = s.tenant_id
            LEFT JOIN arkham_entities t ON r.target_id = t.id AND r.tenant_id = t.tenant_id
            WHERE 1=1
        """
        params: Dict[str, Any] = {}

        query += " AND r.tenant_id = :tenant_id"
        params["tenant_id"] = str(self.get_tenant_id())

        if relationship_type:
            query += " AND r.relationship_type = :rel_type"
            params["rel_type"] = relationship_type

        query += " ORDER BY r.created_at DESC LIMIT :limit OFFSET :offset"
        params["limit"] = limit
        params["offset"] = offset

        rows = await self._db.fetch_all(query, params)

        relationships = []
        for row in rows:
            rel = {
                "id": row["id"],
                "source_id": row["source_id"],
                "target_id": row["target_id"],
                "relationship_type": row["relationship_type"],
                "confidence": row.get("confidence", 1.0),
                "metadata": self._parse_jsonb(row.get("metadata"), {}),
                "created_at": row.get("created_at"),
                "source_name": row.get("source_name"),
                "source_type": row.get("source_type"),
                "target_name": row.get("target_name"),
                "target_type": row.get("target_type"),
            }
            relationships.append(rel)

        return relationships

    async def get_entity_relationships(
        self,
        entity_id: str,
        direction: str = "both",
        relationship_type: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Get relationships for a specific entity.

        Args:
            entity_id: Entity ID
            direction: 'outgoing', 'incoming', or 'both'
            relationship_type: Filter by relationship type

        Returns:
            List of relationship dicts
        """
        if not self._db:
            raise RuntimeError("Entities Shard not initialized")

        if direction == "outgoing":
            where_clause = "r.source_id = :entity_id"
        elif direction == "incoming":
            where_clause = "r.target_id = :entity_id"
        else:
            where_clause = "(r.source_id = :entity_id OR r.target_id = :entity_id)"

        query = f"""
            SELECT r.*,
                   s.name as source_name, s.entity_type as source_type,
                   t.name as target_name, t.entity_type as target_type
            FROM arkham_entity_relationships r
            LEFT JOIN arkham_entities s ON r.source_id = s.id AND r.tenant_id = s.tenant_id
            LEFT JOIN arkham_entities t ON r.target_id = t.id AND r.tenant_id = t.tenant_id
            WHERE {where_clause}
        """
        params: Dict[str, Any] = {"entity_id": entity_id}

        query += " AND r.tenant_id = :tenant_id"
        params["tenant_id"] = str(self.get_tenant_id())

        if relationship_type:
            query += " AND r.relationship_type = :rel_type"
            params["rel_type"] = relationship_type

        query += " ORDER BY r.created_at DESC"

        rows = await self._db.fetch_all(query, params)

        relationships = []
        for row in rows:
            rel = {
                "id": row["id"],
                "source_id": row["source_id"],
                "target_id": row["target_id"],
                "relationship_type": row["relationship_type"],
                "confidence": row.get("confidence", 1.0),
                "metadata": self._parse_jsonb(row.get("metadata"), {}),
                "created_at": row.get("created_at"),
                "source_name": row.get("source_name"),
                "source_type": row.get("source_type"),
                "target_name": row.get("target_name"),
                "target_type": row.get("target_type"),
            }
            relationships.append(rel)

        return relationships
