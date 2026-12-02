"""Semantic search engine using vector similarity."""

import logging
import uuid
from .ranking import ranked_page

from ..models import SearchFilters, SearchQuery, SearchResultItem

logger = logging.getLogger(__name__)


class SemanticSearchEngine:
    """
    Semantic search using pgvector.

    Performs similarity search based on embedding vectors stored in PostgreSQL.
    """

    def __init__(
        self,
        vectors_service,
        documents_service=None,
        embedding_service=None,
        worker_service=None,
        frame=None,
        database_service=None,
    ):
        """
        Initialize semantic search engine.

        Args:
            vectors_service: pgvector storage service
            documents_service: Optional documents service for metadata
            embedding_service: Direct embedding service (for sync calls)
            worker_service: Worker service (for async dispatching)
            frame: ArkhamFrame instance for active project context
        """
        self.vectors = vectors_service
        self.documents = documents_service
        self.embedding_service = embedding_service
        self.worker_service = worker_service
        self.frame = frame

        self.db = database_service or getattr(documents_service, "db", None)

    @property
    def project_id(self):
        return self.frame.active_project_id if self.frame else None

    @property
    def encoder_name(self):
        embed = getattr(self.frame, "shards", {}).get("embed")
        return embed.embedding_manager.get_model_info().name if embed and embed.embedding_manager else None

    async def search(self, query: SearchQuery) -> list[SearchResultItem]:
        vector = await self._embed_query(query.query)
        if not vector:
            return await ranked_page(
                self.db, query, self.project_id,
                warning="Semantic search needs a working embedding model. Try keyword search.",
            )
        return await ranked_page(self.db, query, self.project_id, vector=vector, model=self.encoder_name)

    async def find_similar(self, doc_id: str, limit: int = 10, min_similarity: float = 0.5) -> list[SearchResultItem]:
        query = SearchQuery("", limit=limit, filters=SearchFilters(min_score=min_similarity))
        return await ranked_page(self.db, query, self.project_id, similar_to=doc_id)

    async def _embed_query(self, query: str) -> list[float] | None:
        """
        Generate embedding for query text.

        Args:
            query: Query text

        Returns:
            Embedding vector or None if failed
        """
        # Use the encoder that indexed the documents, regardless of shard load order.
        embed = getattr(self.frame, "shards", {}).get("embed")
        if embed:
            return await embed.embed_text(query)
        # Frame-only deployments may have a configured embedding provider.
        if self.vectors and hasattr(self.vectors, 'embed_text'):
            try:
                result = await self.vectors.embed_text(query)
                if result:
                    return result
            except Exception as e:
                logger.warning(f"Vectors embed_text failed: {e}")

        # Try direct embedding service
        if self.embedding_service:
            try:
                result = await self.embedding_service.embed(query)
                if result and "embedding" in result:
                    return result["embedding"]
            except Exception as e:
                logger.warning(f"Direct embedding failed: {e}")

        # Fallback to worker pool (async dispatch with wait)
        if self.worker_service:
            try:
                job_id = str(uuid.uuid4())
                await self.worker_service.enqueue(
                    pool="gpu-embed",
                    job_id=job_id,
                    payload={"text": query},
                    priority=1,  # High priority for search
                )

                # Wait for result using PostgreSQL polling
                result = await self.worker_service.wait_for_result(
                    job_id=job_id,
                    timeout=10.0,
                    poll_interval=0.1,
                )

                if result and "embedding" in result:
                    return result["embedding"]

            except Exception as e:
                logger.error(f"Worker embedding failed: {e}")

        logger.info("No embedding service available")
        return None
