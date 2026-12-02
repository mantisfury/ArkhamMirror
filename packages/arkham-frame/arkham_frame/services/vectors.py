"""
VectorService - pgvector vector store with IVFFlat indexes and embedding.

Provides vector storage, similarity search, and embedding generation
for semantic search capabilities using PostgreSQL + pgvector.

Uses a single-database architecture with pgvector extension.
"""

from typing import Optional, List, Dict, Any, Tuple
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
import logging
import uuid
import json
from arkham_frame.provider_urls import embedding_credential

logger = logging.getLogger(__name__)


# The selected chunks carry the live document's owner and project. Legacy
# vectors may use doc_id and the chunk ID itself as the vector ID. Check every
# recorded owner and document ID before choosing the most recent vector.
DOCUMENT_VECTORS_CTE = """
    indexed AS (
        SELECT DISTINCT ON (c.id) c.id, c.document_id, e.embedding,
            e.id AS vector_id, e.collection, p AS payload
        FROM arkham_vectors.embeddings e
        CROSS JOIN LATERAL (SELECT arkham_vectors.object_payload(e.payload) AS p) meta
        JOIN selected c ON c.id=coalesce(p->>'chunk_id', e.id)
                       AND c.document_id=coalesce(p->>'document_id', p->>'doc_id')
                       AND (p->>'doc_id' IS NULL OR p->>'doc_id'=c.document_id)
                       AND (NOT (p ? 'tenant_id') OR p->>'tenant_id'=c.tenant_id::text)
        WHERE c.tenant_id IS NOT NULL AND (
            e.collection='arkham_documents'
            OR (e.collection='project_' || c.project_id || '_documents' AND EXISTS (
                SELECT FROM arkham_frame.projects pr
                WHERE pr.id=c.project_id AND pr.tenant_id=c.tenant_id
            ))
        )
        ORDER BY c.id, e.updated_at DESC, e.id
    )
"""


class DistanceMetric(str, Enum):
    """Vector distance metrics."""
    COSINE = "cosine"
    EUCLIDEAN = "euclidean"
    DOT = "dot"


@dataclass
class VectorPoint:
    """A point in vector space."""
    id: str
    vector: List[float]
    payload: Dict[str, Any] = field(default_factory=dict)
    score: Optional[float] = None  # Similarity score when returned from search

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "vector": self.vector,
            "payload": self.payload,
            "score": self.score,
        }


@dataclass
class CollectionInfo:
    """Information about a vector collection."""
    name: str
    vector_size: int
    distance: DistanceMetric
    points_count: int = 0
    indexed_vectors_count: int = 0
    status: str = "green"
    created_at: Optional[datetime] = None
    # IVFFlat specific
    index_type: str = "ivfflat"
    lists: int = 100
    probes: int = 10
    last_reindex: Optional[datetime] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "vector_size": self.vector_size,
            "distance": self.distance.value if isinstance(self.distance, DistanceMetric) else self.distance,
            "points_count": self.points_count,
            "indexed_vectors_count": self.indexed_vectors_count,
            "status": self.status,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "index_type": self.index_type,
            "lists": self.lists,
            "probes": self.probes,
            "last_reindex": self.last_reindex.isoformat() if self.last_reindex else None,
        }


@dataclass
class SearchResult:
    """A vector search result."""
    id: str
    score: float
    payload: Dict[str, Any] = field(default_factory=dict)
    vector: Optional[List[float]] = None

    def to_dict(self) -> Dict[str, Any]:
        result = {
            "id": self.id,
            "score": self.score,
            "payload": self.payload,
        }
        if self.vector:
            result["vector"] = self.vector
        return result


class VectorServiceError(Exception):
    """Base vector service error."""
    pass


class VectorStoreUnavailableError(VectorServiceError):
    """Vector store not available."""
    pass


class CollectionNotFoundError(VectorServiceError):
    """Collection does not exist."""
    def __init__(self, collection: str):
        super().__init__(f"Collection not found: {collection}")
        self.collection = collection


class CollectionExistsError(VectorServiceError):
    """Collection already exists."""
    def __init__(self, collection: str):
        super().__init__(f"Collection already exists: {collection}")
        self.collection = collection


class EmbeddingError(VectorServiceError):
    """Embedding generation failed."""
    pass


class VectorDimensionError(VectorServiceError):
    """Vector dimension mismatch."""
    def __init__(self, expected: int, got: int):
        super().__init__(f"Vector dimension mismatch: expected {expected}, got {got}")
        self.expected = expected
        self.got = got


class UnsupportedDimensionError(VectorServiceError):
    """Model produces vectors exceeding pgvector limit."""
    def __init__(self, model: str, dimensions: int, max_dims: int = 2000):
        super().__init__(
            f"Model '{model}' produces {dimensions}-dimensional embeddings, "
            f"but pgvector IVFFlat supports max {max_dims} dimensions"
        )
        self.model = model
        self.dimensions = dimensions


# Maximum dimensions for pgvector with HNSW/IVFFlat indexes
MAX_PGVECTOR_DIMENSIONS = 2000

# Default embedding dimensions for common models
# Local models (via SentenceTransformer)
LOCAL_EMBEDDING_MODELS = {
    "all-MiniLM-L6-v2": 384,
    "all-mpnet-base-v2": 768,
    "BAAI/bge-m3": 1024,
    "BAAI/bge-large-en-v1.5": 1024,
    "BAAI/bge-base-en-v1.5": 768,
    "BAAI/bge-small-en-v1.5": 384,
    "sentence-transformers/all-MiniLM-L6-v2": 384,
    "sentence-transformers/all-mpnet-base-v2": 768,
    # Legacy short names
    "bge-m3": 1024,
    "bge-large": 1024,
    "bge-base": 768,
    "bge-small": 384,
}

# Cloud API models (via OpenAI-compatible API)
# Only available when cloud LLM is configured (OPENAI_API_KEY or LLM_API_KEY set)
CLOUD_EMBEDDING_MODELS = {
    "text-embedding-3-small": 1536,  # Best cost/quality ratio
    # Note: text-embedding-3-large (3072D) exceeds pgvector's 2000D limit
}

# Combined lookup for backwards compatibility
EMBEDDING_DIMENSIONS = {**LOCAL_EMBEDDING_MODELS, **CLOUD_EMBEDDING_MODELS}


_EMBEDDING_DIMENSIONS = """
    SELECT NULLIF(atttypmod, -1) FROM pg_attribute
    WHERE attrelid = to_regclass('arkham_vectors.embeddings') AND attname = 'embedding'
"""


def _ivfflat_index_name(collection: str) -> str:
    # Match existing index names, including PostgreSQL's folding of unquoted names.
    identifier = "idx_ivfflat_" + collection.replace("-", "_").replace(".", "_").lower()
    return '"' + identifier.replace('"', '""') + '"'


async def _create_ivfflat_index(conn, collection: str, distance: str, lists: int) -> None:
    opclass = {"cosine": "vector_cosine_ops", "euclidean": "vector_l2_ops", "dot": "vector_ip_ops"}[distance]
    # Parameters cannot appear inside a partial index predicate.
    literal = await conn.fetchval("SELECT quote_literal($1::text)", collection)
    await conn.execute(f"""
        CREATE INDEX IF NOT EXISTS {_ivfflat_index_name(collection)}
        ON arkham_vectors.embeddings USING ivfflat (embedding {opclass})
        WITH (lists = {int(lists)}) WHERE collection = {literal}
    """)


class VectorService:
    """
    pgvector vector store service with IVFFlat indexes and embedding support.

    Provides:
        - Collection management (create, delete, list) via PostgreSQL
        - Vector operations (upsert, delete, search) via pgvector
        - IVFFlat indexes with configurable lists/probes
        - Batch operations for performance
        - Optional local or cloud embedding generation
    """

    # Standard collections used by the frame
    COLLECTION_DOCUMENTS = "arkham_documents"
    COLLECTION_CHUNKS = "arkham_chunks"
    COLLECTION_ENTITIES = "arkham_entities"

    def __init__(self, config):
        self.config = config
        self._pool = None
        self._available = False
        self._embedding_model = None
        self._embedding_available = False
        self._default_dimension = 384  # all-MiniLM-L6-v2 default (fast testing)
        # Cloud embedding support
        self._use_cloud_embeddings = False
        self._cloud_embedding_model = None
        self._cloud_api_key = None
        self._cloud_api_url = None
        # IVFFlat default recall target
        self._target_recall = 0.95

    async def initialize(self) -> None:
        """Initialize PostgreSQL/pgvector connection and optional embedding model."""
        import asyncpg

        # JSON codec setup for asyncpg
        async def init_connection(conn):
            """Initialize connection with JSON codecs."""
            await conn.set_type_codec(
                'jsonb',
                encoder=json.dumps,
                decoder=json.loads,
                schema='pg_catalog'
            )
            await conn.set_type_codec(
                'json',
                encoder=json.dumps,
                decoder=json.loads,
                schema='pg_catalog'
            )

        # Initialize PostgreSQL connection pool
        try:
            database_url = self.config.database_url
            if not database_url:
                raise ValueError("DATABASE_URL not configured")

            self._pool = await asyncpg.create_pool(
                database_url,
                min_size=2,
                max_size=10,
                command_timeout=60,
                init=init_connection,  # Set up JSON codecs for each connection
            )

            # Verify pgvector extension is available
            async with self._pool.acquire() as conn:
                result = await conn.fetchval(
                    "SELECT 1 FROM pg_extension WHERE extname = 'vector'"
                )
                if not result:
                    raise ValueError("pgvector extension not installed")

                # Register vector type
                await conn.execute("SELECT '[1,2,3]'::vector")  # Test vector type

                # Read indexes written before the JSONB encoder fix in place.
                # Legacy metadata can be a serialized object; unrelated strings
                # cannot be used for document attribution.
                await conn.execute("""
                    CREATE OR REPLACE FUNCTION arkham_vectors.object_payload(raw jsonb)
                    RETURNS jsonb LANGUAGE plpgsql IMMUTABLE AS $$
                    BEGIN
                        IF jsonb_typeof(raw) = 'string' THEN
                            raw := (raw #>> '{}')::jsonb;
                        END IF;
                        IF jsonb_typeof(raw) = 'object' THEN RETURN raw; END IF;
                        RETURN '{}'::jsonb;
                    EXCEPTION WHEN data_exception THEN
                        RETURN '{}'::jsonb;
                    END $$;
                """)

            self._available = True
            logger.info(f"pgvector connected: {database_url.split('@')[-1]}")

        except Exception as e:
            logger.warning(f"pgvector connection failed: {e}")
            self._available = False

        # Initialize embedding model (only if explicitly configured)
        try:
            import os
            embedding_model = os.environ.get("EMBED_MODEL", "")

            # If not set via env, try to read from settings database
            if not embedding_model:
                embedding_model = await self._get_embedding_model_from_settings()

            # Only load model if explicitly configured - no default auto-load
            # This prevents blocking on first Docker start when no model is cached
            if embedding_model:
                await self._load_embedding_model(embedding_model)
            else:
                logger.info("Embedding model not configured - semantic search disabled")
                logger.info("Set EMBED_MODEL env var or configure in Settings > Advanced")
                self._embedding_available = False
        except Exception as e:
            logger.warning(f"Embedding model failed to load: {e}")
            self._embedding_available = False

        # Ensure standard collections exist
        if self._available:
            await self._ensure_standard_collections()

    async def _get_embedding_model_from_settings(self) -> str:
        """
        Try to read embedding model from settings database.

        Returns empty string if not found or database unavailable.
        """
        if not self._pool:
            return ""

        try:
            async with self._pool.acquire() as conn:
                row = await conn.fetchrow(
                    "SELECT value FROM arkham_settings WHERE key = $1",
                    "advanced.embedding_model"
                )
                if row and row["value"]:
                    value = row["value"]
                    if isinstance(value, str):
                        return value.strip('"')
                    return str(value) if value else ""
                return ""
        except Exception as e:
            logger.debug(f"Could not read embedding model from settings: {e}")
            return ""

    async def _load_embedding_model(self, model_name: str) -> None:
        """Load an embedding model (local or cloud API)."""
        import os

        # Check if this is a cloud API model
        if model_name in CLOUD_EMBEDDING_MODELS:
            await self._load_cloud_embedding_model(model_name)
            return

        # Validate dimension limit for local models
        dims = LOCAL_EMBEDDING_MODELS.get(model_name, 0)
        if dims > MAX_PGVECTOR_DIMENSIONS:
            raise UnsupportedDimensionError(model_name, dims, MAX_PGVECTOR_DIMENSIONS)

        # Load local model via SentenceTransformer
        # Run in thread pool to avoid blocking the event loop during model download/load
        try:
            import asyncio
            from sentence_transformers import SentenceTransformer

            def _load_model():
                return SentenceTransformer(model_name)

            logger.info(f"Loading embedding model '{model_name}' (this may download on first use)...")
            self._embedding_model = await asyncio.to_thread(_load_model)
            self._default_dimension = self._embedding_model.get_sentence_embedding_dimension()

            # Final dimension check
            if self._default_dimension > MAX_PGVECTOR_DIMENSIONS:
                raise UnsupportedDimensionError(model_name, self._default_dimension, MAX_PGVECTOR_DIMENSIONS)

            self._embedding_available = True
            self._use_cloud_embeddings = False
            logger.info(f"Local embedding model loaded: {model_name} (dim={self._default_dimension})")

        except ImportError:
            logger.warning("sentence-transformers not installed, embedding disabled")
            self._embedding_available = False
        except Exception as e:
            logger.warning(f"Failed to load embedding model {model_name}: {e}")
            self._embedding_available = False

    async def _load_cloud_embedding_model(self, model_name: str) -> None:
        """Configure cloud API embedding model."""
        endpoint, api_key = embedding_credential(self.config.configured_llm_endpoint)
        if not api_key:
            _, api_key = llm_credential(endpoint, self.config.configured_llm_endpoint)
        if not api_key:
            logger.warning(
                f"Cloud embedding model '{model_name}' requires a key for the configured provider. "
                "Falling back to local model."
            )
            await self._load_embedding_model("all-MiniLM-L6-v2")
            return

        # Validate dimension limit
        dims = CLOUD_EMBEDDING_MODELS[model_name]
        if dims > MAX_PGVECTOR_DIMENSIONS:
            raise UnsupportedDimensionError(model_name, dims, MAX_PGVECTOR_DIMENSIONS)

        # Configure cloud embedding
        self._cloud_api_key = api_key
        self._cloud_api_url = endpoint
        self._cloud_embedding_model = model_name
        self._default_dimension = dims
        self._use_cloud_embeddings = True
        self._embedding_available = True
        self._embedding_model = None

        logger.info(
            f"Cloud embedding configured: {model_name} (dim={self._default_dimension}) "
            f"via {self._cloud_api_url}"
        )

    def is_using_cloud_embeddings(self) -> bool:
        """Check if cloud API embeddings are in use."""
        return self._use_cloud_embeddings

    def get_embedding_model_info(self) -> dict:
        """Get information about the current embedding configuration."""
        return {
            "model": self._cloud_embedding_model if self._use_cloud_embeddings else
                     (self._embedding_model.get_config_dict().get("model_name_or_path", "unknown")
                      if self._embedding_model else None),
            "dimensions": self._default_dimension,
            "is_cloud": self._use_cloud_embeddings,
            "api_url": self._cloud_api_url if self._use_cloud_embeddings else None,
            "available": self._embedding_available,
        }

    async def _ensure_standard_collections(self) -> None:
        """Ensure standard collections exist with correct dimensions."""
        async with self._pool.acquire() as conn:
            fixed_dimensions = await conn.fetchval(_EMBEDDING_DIMENSIONS)
        dimension = fixed_dimensions or self._default_dimension
        standard = [
            (self.COLLECTION_DOCUMENTS, 316),
            (self.COLLECTION_CHUNKS, 1000),
            (self.COLLECTION_ENTITIES, 707),
        ]

        for collection_name, lists in standard:
            try:
                if await self.collection_exists(collection_name):
                    # Check if existing collection has matching dimension
                    info = await self.get_collection(collection_name)
                    if info.vector_size != dimension:
                        if info.points_count == 0:
                            # Keep existing settings and never delete vectors on startup.
                            async with self._pool.acquire() as conn:
                                await conn.execute("""
                                    UPDATE arkham_vectors.collections SET vector_size = $2
                                    WHERE name = $1 AND NOT EXISTS (
                                        SELECT 1 FROM arkham_vectors.embeddings WHERE collection = $1
                                    )
                                """, collection_name, dimension)
                        else:
                            logger.warning(
                                f"Collection {collection_name} has wrong dimension "
                                f"({info.vector_size} vs {dimension}) but contains {info.points_count} vectors."
                            )
                else:
                    await self.create_collection(
                        name=collection_name,
                        vector_size=dimension,
                        distance=DistanceMetric.COSINE,
                        lists=lists,
                    )
                    logger.info(f"Created standard collection: {collection_name} (dim={dimension})")
            except Exception as e:
                logger.warning(f"Failed to ensure collection {collection_name}: {e}")

    async def shutdown(self) -> None:
        """Close PostgreSQL connection pool."""
        if self._pool:
            await self._pool.close()
        self._pool = None
        self._available = False
        self._embedding_model = None
        self._embedding_available = False
        logger.info("VectorService shutdown complete")

    def is_available(self) -> bool:
        """Check if pgvector is available."""
        return self._available

    def embedding_available(self) -> bool:
        """Check if embedding generation is available."""
        return self._embedding_available

    # =========================================================================
    # IVFFlat Parameter Helpers
    # =========================================================================

    def _optimal_lists(self, expected_rows: int) -> int:
        """Calculate optimal IVFFlat lists parameter."""
        if expected_rows < 1000:
            return 10
        elif expected_rows < 1_000_000:
            return max(10, expected_rows // 1000)
        else:
            return max(100, int(expected_rows ** 0.5))

    def _optimal_probes(self, lists: int, target_recall: float = None) -> int:
        """Calculate optimal probes for target recall."""
        if target_recall is None:
            target_recall = self._target_recall

        if target_recall >= 0.99:
            return max(lists // 2, int(lists ** 0.5) * 3)
        elif target_recall >= 0.95:
            return max(10, int(lists ** 0.5))
        else:
            return max(5, lists // 10)

    # =========================================================================
    # Collection Management
    # =========================================================================

    async def create_collection(
        self,
        name: str,
        vector_size: int,
        distance: DistanceMetric = DistanceMetric.COSINE,
        lists: int = None,
        expected_rows: int = 100000,
        project_id: str = None,
    ) -> CollectionInfo:
        """Create a collection using an index when the embedding column supports it."""
        if not self._available:
            raise VectorStoreUnavailableError("pgvector not available")

        # Apply project prefix if provided
        collection_name = f"project_{project_id}_{name}" if project_id else name

        # Calculate optimal IVFFlat parameters
        if lists is None:
            lists = self._optimal_lists(expected_rows)
        probes = self._optimal_probes(lists)

        try:
            async with self._pool.acquire() as conn:
                # Check if collection exists
                existing = await conn.fetchval(
                    "SELECT 1 FROM arkham_vectors.collections WHERE name = $1",
                    collection_name
                )
                if existing:
                    raise CollectionExistsError(collection_name)

                async with conn.transaction():
                    fixed_dimensions = await conn.fetchval(_EMBEDDING_DIMENSIONS)
                    if fixed_dimensions is not None and vector_size != fixed_dimensions:
                        raise VectorDimensionError(fixed_dimensions, vector_size)
                    index_type = "ivfflat" if fixed_dimensions is not None else "none"
                    await conn.execute("""
                        INSERT INTO arkham_vectors.collections
                            (name, vector_size, distance_metric, index_type, lists, probes)
                        VALUES ($1, $2, $3, $4, $5, $6)
                    """, collection_name, vector_size, distance.value, index_type, lists, probes)

                    if index_type == "ivfflat":
                        await _create_ivfflat_index(conn, collection_name, distance.value, lists)

            logger.info(f"Created collection: {collection_name} (size={vector_size}, lists={lists})")

            return CollectionInfo(
                name=collection_name,
                vector_size=vector_size,
                distance=distance,
                created_at=datetime.utcnow(),
                index_type=index_type,
                lists=lists,
                probes=probes,
            )

        except (CollectionExistsError, VectorDimensionError):
            raise
        except Exception as e:
            raise VectorServiceError(f"Failed to create collection: {e}")

    async def delete_collection(self, name: str) -> bool:
        """Delete a collection and its index."""
        if not self._available:
            raise VectorStoreUnavailableError("pgvector not available")

        try:
            async with self._pool.acquire() as conn:
                async with conn.transaction():
                    # Delete vectors
                    await conn.execute(
                        "DELETE FROM arkham_vectors.embeddings WHERE collection = $1",
                        name
                    )

                    # Drop index
                    await conn.execute(f"DROP INDEX IF EXISTS arkham_vectors.{_ivfflat_index_name(name)}")

                    # Delete metadata
                    result = await conn.execute(
                        "DELETE FROM arkham_vectors.collections WHERE name = $1",
                        name
                    )

            deleted = "DELETE 1" in result
            if deleted:
                logger.info(f"Deleted collection: {name}")
            return deleted

        except Exception as e:
            raise VectorServiceError(f"Failed to delete collection: {e}")

    async def collection_exists(self, name: str) -> bool:
        """Check if a collection exists."""
        if not self._available:
            return False

        try:
            async with self._pool.acquire() as conn:
                result = await conn.fetchval(
                    "SELECT 1 FROM arkham_vectors.collections WHERE name = $1",
                    name
                )
                return result is not None
        except Exception:
            return False

    async def get_collection(self, name: str) -> CollectionInfo:
        """Get collection information."""
        if not self._available:
            raise VectorStoreUnavailableError("pgvector not available")

        try:
            async with self._pool.acquire() as conn:
                # Get collection metadata
                row = await conn.fetchrow(
                    "SELECT * FROM arkham_vectors.collections WHERE name = $1",
                    name
                )
                if not row:
                    raise CollectionNotFoundError(name)

                # Get actual vector count
                count = await conn.fetchval(
                    "SELECT COUNT(*) FROM arkham_vectors.embeddings WHERE collection = $1",
                    name
                )

                # Parse distance metric
                distance_str = row['distance_metric']
                distance = DistanceMetric(distance_str) if distance_str else DistanceMetric.COSINE

                return CollectionInfo(
                    name=name,
                    vector_size=row['vector_size'],
                    distance=distance,
                    points_count=count or 0,
                    indexed_vectors_count=row['vector_count'] or 0,
                    status="green",
                    created_at=row['created_at'],
                    index_type=row['index_type'] or 'ivfflat',
                    lists=row['lists'] or 100,
                    probes=row['probes'] or 10,
                    last_reindex=row['last_reindex'],
                )

        except CollectionNotFoundError:
            raise
        except Exception as e:
            raise VectorServiceError(f"Failed to get collection info: {e}")

    async def list_collections(self) -> List[CollectionInfo]:
        """List all collections."""
        if not self._available:
            return []

        try:
            async with self._pool.acquire() as conn:
                rows = await conn.fetch(
                    "SELECT * FROM arkham_vectors.collections ORDER BY name"
                )

                result = []
                for row in rows:
                    count = await conn.fetchval(
                        "SELECT COUNT(*) FROM arkham_vectors.embeddings WHERE collection = $1",
                        row['name']
                    )

                    distance_str = row['distance_metric']
                    distance = DistanceMetric(distance_str) if distance_str else DistanceMetric.COSINE

                    result.append(CollectionInfo(
                        name=row['name'],
                        vector_size=row['vector_size'],
                        distance=distance,
                        points_count=count or 0,
                        indexed_vectors_count=row['vector_count'] or 0,
                        status="green",
                        created_at=row['created_at'],
                        index_type=row['index_type'] or 'ivfflat',
                        lists=row['lists'] or 100,
                        probes=row['probes'] or 10,
                        last_reindex=row['last_reindex'],
                    ))

                return result

        except Exception as e:
            logger.error(f"Failed to list collections: {e}")
            return []

    # =========================================================================
    # Vector Operations
    # =========================================================================

    async def upsert(
        self,
        collection: str,
        points: List[VectorPoint],
    ) -> int:
        """Upsert vectors into a collection."""
        if not self._available:
            raise VectorStoreUnavailableError("pgvector not available")

        if not points:
            return 0

        try:
            async with self._pool.acquire() as conn:
                # Verify collection exists
                exists = await conn.fetchval(
                    "SELECT 1 FROM arkham_vectors.collections WHERE name = $1",
                    collection
                )
                if not exists:
                    raise CollectionNotFoundError(collection)

                # asyncpg's JSONB codec handles encoding. Passing dumps(payload)
                # here would persist a JSON string inside the column.
                await conn.executemany("""
                    INSERT INTO arkham_vectors.embeddings (id, collection, embedding, payload)
                    VALUES ($1, $2, $3::vector, $4::jsonb)
                    ON CONFLICT (id) DO UPDATE SET
                        embedding = EXCLUDED.embedding,
                        payload = EXCLUDED.payload,
                        updated_at = CURRENT_TIMESTAMP
                """, [
                    (p.id, collection, str(p.vector), json.loads(p.payload) if isinstance(p.payload, str) else p.payload)
                    for p in points
                ])

            logger.debug(f"Upserted {len(points)} vectors to {collection}")
            return len(points)

        except CollectionNotFoundError:
            raise
        except Exception as e:
            raise VectorServiceError(f"Failed to upsert vectors: {e}")

    async def upsert_single(
        self,
        collection: str,
        id: str,
        vector: List[float],
        payload: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Upsert a single vector."""
        point = VectorPoint(id=id, vector=vector, payload=payload or {})
        count = await self.upsert(collection, [point])
        return count == 1

    async def delete_vectors(
        self,
        collection: str,
        ids: List[str],
    ) -> int:
        """Delete vectors by ID."""
        if not self._available:
            raise VectorStoreUnavailableError("pgvector not available")

        if not ids:
            return 0

        try:
            async with self._pool.acquire() as conn:
                result = await conn.execute(
                    "DELETE FROM arkham_vectors.embeddings WHERE collection = $1 AND id = ANY($2)",
                    collection, ids
                )
                deleted = int(result.split()[-1]) if result else 0

            logger.debug(f"Deleted {deleted} vectors from {collection}")
            return deleted

        except Exception as e:
            raise VectorServiceError(f"Failed to delete vectors: {e}")

    async def delete_by_filter(
        self,
        collection: str,
        filter: Dict[str, Any],
    ) -> bool:
        """Delete vectors matching a filter."""
        if not self._available:
            raise VectorStoreUnavailableError("pgvector not available")

        try:
            async with self._pool.acquire() as conn:
                await conn.execute(
                    "DELETE FROM arkham_vectors.embeddings WHERE collection = $1 AND arkham_vectors.object_payload(payload) @> $2::jsonb",
                    collection, filter
                )

            logger.debug(f"Deleted vectors by filter from {collection}")
            return True

        except Exception as e:
            raise VectorServiceError(f"Failed to delete vectors by filter: {e}")

    async def get_vector(
        self,
        collection: str,
        id: str,
        with_vector: bool = False,
    ) -> Optional[VectorPoint]:
        """Get a vector by ID."""
        if not self._available:
            raise VectorStoreUnavailableError("pgvector not available")

        try:
            async with self._pool.acquire() as conn:
                if with_vector:
                    row = await conn.fetchrow(
                        "SELECT id, embedding, arkham_vectors.object_payload(payload) AS payload FROM arkham_vectors.embeddings WHERE collection = $1 AND id = $2",
                        collection, id
                    )
                else:
                    row = await conn.fetchrow(
                        "SELECT id, arkham_vectors.object_payload(payload) AS payload FROM arkham_vectors.embeddings WHERE collection = $1 AND id = $2",
                        collection, id
                    )

                if row:
                    vector = json.loads(row['embedding']) if with_vector and row.get('embedding') else []
                    return VectorPoint(
                        id=row['id'],
                        vector=vector,
                        payload=row['payload'] or {},
                    )

                return None

        except Exception as e:
            raise VectorServiceError(f"Failed to get vector: {e}")

    # =========================================================================
    # Search Operations
    # =========================================================================

    async def search(
        self,
        collection: str,
        query_vector: List[float],
        limit: int = 10,
        filter: Optional[Dict[str, Any]] = None,
        score_threshold: Optional[float] = None,
        with_vectors: bool = False,
        recall_target: Optional[float] = None,
    ) -> List[SearchResult]:
        """Search for similar vectors using IVFFlat."""
        if not self._available:
            raise VectorStoreUnavailableError("pgvector not available")

        try:
            async with self._pool.acquire() as conn:
                # Get collection info for probes setting
                coll = await conn.fetchrow(
                    "SELECT lists, probes, distance_metric FROM arkham_vectors.collections WHERE name = $1",
                    collection
                )
                if not coll:
                    raise CollectionNotFoundError(collection)

                # Calculate probes for this search
                if recall_target:
                    probes = self._optimal_probes(coll['lists'], recall_target)
                else:
                    probes = coll['probes']

                # Set probes for this query
                await conn.execute(f"SET LOCAL ivfflat.probes = {probes}")

                # Determine distance operator
                distance_metric = coll['distance_metric'] or 'cosine'
                distance_ops = {
                    'cosine': '<=>',
                    'euclidean': '<->',
                    'dot': '<#>',
                }
                op = distance_ops.get(distance_metric, '<=>')

                # Build score expression (higher = better)
                if distance_metric == 'cosine':
                    score_expr = f"1 - (embedding {op} $1::vector)"
                elif distance_metric == 'dot':
                    score_expr = f"-(embedding {op} $1::vector)"
                else:
                    score_expr = f"embedding {op} $1::vector"

                # Build select columns
                select_cols = f"id, arkham_vectors.object_payload(payload) AS payload, {score_expr} AS score"
                if with_vectors:
                    select_cols += ", embedding"

                # Build query
                sql = f"""
                    SELECT {select_cols}
                    FROM arkham_vectors.embeddings
                    WHERE collection = $2
                """
                params = [str(query_vector), collection]
                param_idx = 3

                # Add filter
                if filter:
                    sql += f" AND arkham_vectors.object_payload(payload) @> ${param_idx}::jsonb"
                    params.append(filter)
                    param_idx += 1

                # Add score threshold
                if score_threshold and distance_metric == 'cosine':
                    sql += f" AND {score_expr} >= ${param_idx}"
                    params.append(score_threshold)
                    param_idx += 1

                # Order and limit
                sql += f" ORDER BY embedding {op} $1::vector LIMIT ${param_idx}"
                params.append(limit)

                rows = await conn.fetch(sql, *params)

                return [
                    SearchResult(
                        id=r['id'],
                        score=float(r['score']),
                        payload=r['payload'] or {},
                        vector=json.loads(r['embedding']) if with_vectors and r.get('embedding') else None,
                    )
                    for r in rows
                ]

        except CollectionNotFoundError:
            raise
        except Exception as e:
            raise VectorServiceError(f"Search failed: {e}")

    async def search_text(
        self,
        collection: str,
        text: str,
        limit: int = 10,
        filter: Optional[Dict[str, Any]] = None,
        score_threshold: Optional[float] = None,
    ) -> List[SearchResult]:
        """Search using text (requires embedding model)."""
        if not self._embedding_available:
            raise EmbeddingError("Embedding model not available")

        vector = await self.embed_text(text)
        return await self.search(
            collection=collection,
            query_vector=vector,
            limit=limit,
            filter=filter,
            score_threshold=score_threshold,
        )

    async def search_batch(
        self,
        collection: str,
        query_vectors: List[List[float]],
        limit: int = 10,
        filter: Optional[Dict[str, Any]] = None,
    ) -> List[List[SearchResult]]:
        """Batch search for multiple query vectors."""
        # For simplicity, execute searches sequentially
        # Could be optimized with LATERAL join for better performance
        results = []
        for query_vector in query_vectors:
            result = await self.search(
                collection=collection,
                query_vector=query_vector,
                limit=limit,
                filter=filter,
            )
            results.append(result)
        return results

    # =========================================================================
    # Embedding Operations
    # =========================================================================

    async def embed_text(self, text: str) -> List[float]:
        """Generate embedding for text (local or cloud API)."""
        if not self._embedding_available:
            raise EmbeddingError("Embedding model not available")

        # Use cloud API if configured
        if self._use_cloud_embeddings:
            embeddings = await self._embed_via_cloud_api([text])
            return embeddings[0]

        # Use local model
        try:
            embedding = self._embedding_model.encode(text, convert_to_numpy=True)
            return embedding.tolist()
        except Exception as e:
            raise EmbeddingError(f"Failed to generate embedding: {e}")

    async def embed_texts(self, texts: List[str]) -> List[List[float]]:
        """Generate embeddings for multiple texts (local or cloud API)."""
        if not self._embedding_available:
            raise EmbeddingError("Embedding model not available")

        if not texts:
            return []

        # Use cloud API if configured
        if self._use_cloud_embeddings:
            return await self._embed_via_cloud_api(texts)

        # Use local model
        try:
            embeddings = self._embedding_model.encode(texts, convert_to_numpy=True)
            return [e.tolist() for e in embeddings]
        except Exception as e:
            raise EmbeddingError(f"Failed to generate embeddings: {e}")

    async def _embed_via_cloud_api(self, texts: List[str]) -> List[List[float]]:
        """Generate embeddings via OpenAI-compatible cloud API."""
        import httpx

        if not self._cloud_api_key:
            raise EmbeddingError("Cloud API key not configured")

        try:
            async with httpx.AsyncClient(timeout=60, follow_redirects=False) as client:
                response = await client.post(
                    f"{self._cloud_api_url}/embeddings",
                    headers={
                        "Authorization": f"Bearer {self._cloud_api_key}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": self._cloud_embedding_model,
                        "input": texts,
                    },
                )
                response.raise_for_status()
                data = response.json()

                # Sort by index to maintain order
                sorted_embeddings = sorted(data["data"], key=lambda x: x["index"])
                embeddings = [e["embedding"] for e in sorted_embeddings]

                logger.debug(
                    f"Cloud embedding API: {len(texts)} texts, "
                    f"{data.get('usage', {}).get('total_tokens', 'N/A')} tokens"
                )
                return embeddings

        except httpx.HTTPStatusError as e:
            if e.response.status_code == 401:
                raise EmbeddingError("Cloud embedding API authentication failed - check API key")
            elif e.response.status_code == 429:
                raise EmbeddingError("Cloud embedding API rate limit exceeded")
            else:
                raise EmbeddingError(f"Cloud embedding API error: {e.response.status_code}")
        except httpx.TimeoutException:
            raise EmbeddingError("Cloud embedding API request timed out")
        except Exception as e:
            raise EmbeddingError(f"Cloud embedding API failed: {e}")

    async def embed_and_upsert(
        self,
        collection: str,
        items: List[Dict[str, Any]],
        text_field: str = "text",
        id_field: str = "id",
    ) -> int:
        """Embed texts and upsert to collection."""
        if not self._embedding_available:
            raise EmbeddingError("Embedding model not available")

        if not items:
            return 0

        # Extract texts
        texts = [item.get(text_field, "") for item in items]

        # Generate embeddings
        embeddings = await self.embed_texts(texts)

        # Build points
        points = []
        for i, item in enumerate(items):
            payload = {k: v for k, v in item.items() if k != text_field}

            points.append(VectorPoint(
                id=str(item.get(id_field, str(uuid.uuid4()))),
                vector=embeddings[i],
                payload=payload,
            ))

        # Upsert
        return await self.upsert(collection, points)

    # =========================================================================
    # Utility Methods
    # =========================================================================

    async def count(self, collection: str) -> int:
        """Get vector count in collection."""
        try:
            async with self._pool.acquire() as conn:
                count = await conn.fetchval(
                    "SELECT COUNT(*) FROM arkham_vectors.embeddings WHERE collection = $1",
                    collection
                )
                return count or 0
        except Exception:
            return 0

    async def scroll(
        self,
        collection: str,
        limit: int = 100,
        offset: Optional[str] = None,
        filter: Optional[Dict[str, Any]] = None,
        with_vectors: bool = False,
    ) -> Tuple[List[VectorPoint], Optional[str]]:
        """Scroll through vectors in a collection (cursor-based pagination)."""
        if not self._available:
            raise VectorStoreUnavailableError("pgvector not available")

        try:
            async with self._pool.acquire() as conn:
                # Build select columns
                select_cols = "id, arkham_vectors.object_payload(payload) AS payload"
                if with_vectors:
                    select_cols += ", embedding"

                # Build query
                sql = f"""
                    SELECT {select_cols}
                    FROM arkham_vectors.embeddings
                    WHERE collection = $1
                """
                params = [collection]
                param_idx = 2

                # Cursor-based pagination (use ID as cursor)
                if offset:
                    sql += f" AND id > ${param_idx}"
                    params.append(offset)
                    param_idx += 1

                # Add filter
                if filter:
                    sql += f" AND arkham_vectors.object_payload(payload) @> ${param_idx}::jsonb"
                    params.append(filter)
                    param_idx += 1

                # Order and limit (fetch one extra to detect if more exist)
                sql += f" ORDER BY id LIMIT ${param_idx}"
                params.append(limit + 1)

                rows = await conn.fetch(sql, *params)

                # Check if there are more results
                has_more = len(rows) > limit
                if has_more:
                    rows = rows[:limit]

                points = [
                    VectorPoint(
                        id=r['id'],
                        vector=json.loads(r['embedding']) if with_vectors and r.get('embedding') else [],
                        payload=r['payload'] or {},
                    )
                    for r in rows
                ]

                next_offset = rows[-1]['id'] if has_more and rows else None
                return points, next_offset

        except Exception as e:
            raise VectorServiceError(f"Scroll failed: {e}")

    async def get_stats(self) -> Dict[str, Any]:
        """Get vector service statistics."""
        embedding_model_name = None
        if self._embedding_model is not None:
            try:
                embedding_model_name = getattr(
                    self._embedding_model,
                    "model_card_data",
                    {}
                ).get("model_name", None)
                if not embedding_model_name:
                    embedding_model_name = str(getattr(
                        self._embedding_model, "_model_card_vars", {}
                    ).get("model_name", "unknown"))
            except Exception:
                embedding_model_name = "loaded"

        stats = {
            "available": self._available,
            "backend": "pgvector",
            "embedding_available": self._embedding_available,
            "embedding_dimension": self._default_dimension if self._embedding_available else None,
            "embedding_model": embedding_model_name,
            "is_cloud_embedding": self._use_cloud_embeddings,
            "collections": [],
        }

        if self._available:
            try:
                collections = await self.list_collections()
                stats["collections"] = [c.to_dict() for c in collections]
                stats["total_vectors"] = sum(c.points_count for c in collections)
            except Exception as e:
                logger.error(f"Failed to get vector stats: {e}")

        return stats

    # =========================================================================
    # Maintenance Operations (for Settings UI)
    # =========================================================================

    async def reindex_collection(self, name: str) -> Dict[str, Any]:
        """
        Rebuild IVFFlat index for a collection.

        Call this from Settings UI when user requests manual reindex.
        """
        if not self._available:
            raise VectorStoreUnavailableError("pgvector not available")

        logger.info(f"Starting reindex for collection '{name}'")

        try:
            async with self._pool.acquire() as conn:
                # Get collection info
                coll = await conn.fetchrow(
                    "SELECT * FROM arkham_vectors.collections WHERE name = $1",
                    name
                )
                if not coll:
                    raise CollectionNotFoundError(name)

                # Get actual count
                count = await conn.fetchval(
                    "SELECT COUNT(*) FROM arkham_vectors.embeddings WHERE collection = $1",
                    name
                )

                fixed_dimensions = await conn.fetchval(_EMBEDDING_DIMENSIONS)
                if coll["index_type"] != "ivfflat" or fixed_dimensions is None:
                    return {"collection": name, "vectors": count, "status": "skipped",
                            "reason": "No managed IVFFlat index for this collection"}

                new_lists = self._optimal_lists(count)
                new_probes = self._optimal_probes(new_lists, self._target_recall)
                async with conn.transaction():
                    await conn.execute(f"DROP INDEX IF EXISTS arkham_vectors.{_ivfflat_index_name(name)}")
                    await _create_ivfflat_index(conn, name, coll["distance_metric"], new_lists)
                    await conn.execute("""
                        UPDATE arkham_vectors.collections
                        SET lists = $2, probes = $3, last_reindex = NOW(), vector_count = $4
                        WHERE name = $1
                    """, name, new_lists, new_probes, count)

            logger.info(f"Reindex complete for '{name}': lists={new_lists}, probes={new_probes}, vectors={count}")

            return {
                "collection": name,
                "vectors": count,
                "lists": new_lists,
                "probes": new_probes,
                "status": "success",
            }

        except CollectionNotFoundError:
            raise
        except Exception as e:
            logger.error(f"Reindex failed for '{name}': {e}")
            raise VectorServiceError(f"Reindex failed: {e}")

    async def reindex_all(self) -> List[Dict[str, Any]]:
        """Reindex all collections. Called from Settings UI or scheduled task."""
        results = []

        collections = await self.list_collections()
        for coll in collections:
            try:
                result = await self.reindex_collection(coll.name)
                results.append(result)
            except Exception as e:
                results.append({
                    "collection": coll.name,
                    "status": "error",
                    "error": str(e),
                })

        return results
