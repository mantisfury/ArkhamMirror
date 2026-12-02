"""Parse Shard - Entity extraction and NER."""

import asyncio
import logging
from uuid import UUID
from weakref import WeakValueDictionary

from arkham_frame.middleware.tenant import get_current_tenant_id, set_current_tenant_id
import uuid
from pathlib import Path

from arkham_frame.shard_interface import ArkhamShard

from .api import init_api, router
from .extractors import NERExtractor, DateExtractor, LocationExtractor, RelationExtractor
from .linkers import EntityLinker, CoreferenceResolver
from .chunker import TextChunker

logger = logging.getLogger(__name__)


class ParseShard(ArkhamShard):
    """
    Parse shard for ArkhamFrame.

    Handles:
    - Named entity recognition (NER)
    - Date/time extraction
    - Location extraction and geocoding
    - Entity relationship extraction
    - Entity linking to canonical entities
    - Coreference resolution
    - Text chunking for embeddings
    """

    name = "parse"
    version = "0.1.0"
    description = "Entity extraction, NER, and text chunking"

    def __init__(self):
        super().__init__()  # Auto-loads manifest from shard.yaml
        self.ner_extractor: NERExtractor | None = None
        self.date_extractor: DateExtractor | None = None
        self.location_extractor: LocationExtractor | None = None
        self.relation_extractor: RelationExtractor | None = None
        self.entity_linker: EntityLinker | None = None
        self.coref_resolver: CoreferenceResolver | None = None
        self.chunker: TextChunker | None = None

        self._frame = None
        self._config = None
        self._parse_locks = WeakValueDictionary()

    async def initialize(self, frame) -> None:
        """
        Initialize the shard with Frame services.

        Args:
            frame: The ArkhamFrame instance
        """
        self._frame = frame
        self._config = frame.config

        logger.info("Initializing Parse Shard...")

        # Get services
        db_service = frame.get_service("database")
        worker_service = frame.get_service("workers")
        event_bus = frame.get_service("events")

        # Initialize extractors
        self.ner_extractor = NERExtractor(
            model_name=self._config.get("parse.spacy_model", "en_core_web_sm")
        )

        # Initialize NER in background (loading spaCy model is slow)
        # In production, this should be done in worker process
        try:
            self.ner_extractor.initialize()
        except Exception as e:
            logger.warning(f"Could not initialize NER extractor: {e}")

        self.date_extractor = DateExtractor()
        self.location_extractor = LocationExtractor()
        self.relation_extractor = RelationExtractor()

        # Initialize linkers
        self.entity_linker = EntityLinker(database_service=db_service)
        self.coref_resolver = CoreferenceResolver()

        # Initialize chunker
        chunk_size = self._config.get("parse.chunk_size", 500)
        chunk_overlap = self._config.get("parse.chunk_overlap", 50)
        chunk_method = self._config.get("parse.chunk_method", "sentence")

        self.chunker = TextChunker(
            chunk_size=chunk_size,
            overlap=chunk_overlap,
            method=chunk_method,
        )

        # Initialize API
        init_api(
            ner_extractor=self.ner_extractor,
            date_extractor=self.date_extractor,
            location_extractor=self.location_extractor,
            relation_extractor=self.relation_extractor,
            entity_linker=self.entity_linker,
            coref_resolver=self.coref_resolver,
            chunker=self.chunker,
            worker_service=worker_service,
            event_bus=event_bus,
            parse_shard=self,
        )

        # Register workers with Frame
        if worker_service:
            from .workers import NERWorker
            worker_service.register_worker(NERWorker)
            logger.info("Registered NERWorker to cpu-ner pool")

        # Subscribe to events
        if event_bus:
            await event_bus.subscribe("ingest.job.completed", self._on_document_ingested)
            await event_bus.subscribe("ocr.document.completed", self._on_document_ingested)
            await event_bus.subscribe("worker.job.completed", self._on_worker_completed)

        logger.info("Parse Shard initialized")

    async def shutdown(self) -> None:
        """Clean up shard resources."""
        logger.info("Shutting down Parse Shard...")

        # Unregister workers
        if self._frame:
            worker_service = self._frame.get_service("workers")
            if worker_service:
                from .workers import NERWorker
                worker_service.unregister_worker(NERWorker)
                logger.info("Unregistered NERWorker from cpu-ner pool")

        # Unsubscribe from events
        if self._frame:
            event_bus = self._frame.get_service("events")
            if event_bus:
                await event_bus.unsubscribe("ingest.job.completed", self._on_document_ingested)
                await event_bus.unsubscribe("ocr.document.completed", self._on_document_ingested)
                await event_bus.unsubscribe("worker.job.completed", self._on_worker_completed)

        self.ner_extractor = None
        self.date_extractor = None
        self.location_extractor = None
        self.relation_extractor = None
        self.entity_linker = None
        self.coref_resolver = None
        self.chunker = None

        logger.info("Parse Shard shutdown complete")

    def get_routes(self):
        """Return FastAPI router for this shard."""
        return router

    async def _notify(self, event_type: str, payload: dict, source: str):
        """Notifications enrich the index. Their failure cannot undo stored text."""
        try:
            await self._frame.get_service("events").emit(event_type, payload, source=source)
        except Exception:
            logger.exception("Could not notify listeners for %s", event_type)

    async def _on_document_ingested(self, event: dict) -> None:
        """Process saved pages after ingestion or manual OCR."""
        payload = event.get("payload", event)
        if payload.get("index_handled"):
            return  # Intake and manual OCR already awaited mandatory indexing.
        doc_id = payload.get("document_id") or (payload.get("result") or {}).get("document_id")
        if doc_id:
            await self.parse_document(doc_id)

    async def _on_worker_completed(self, event: dict) -> None:
        payload = event.get("payload", event)
        if payload.get("job_type") == "parse_document":
            await self._on_document_ingested(event)

    # --- Public API for other shards ---

    async def parse_text(
        self,
        text: str,
        doc_id: str | None = None,
    ) -> dict:
        """
        Parse text and extract entities.

        Args:
            text: Text to parse
            doc_id: Optional document ID

        Returns:
            Parse result dict with entities, dates, locations
        """
        from time import time

        start_time = time()

        # Extract entities
        entities = self.ner_extractor.extract(text, doc_id)

        # Extract dates
        dates = self.date_extractor.extract(text, doc_id)

        # Extract locations (from NER GPE entities)
        locations = []

        # Extract relationships
        relationships = self.relation_extractor.extract(text, entities, doc_id)

        # Chunk text
        chunks = self.chunker.chunk_text(text, doc_id or "temp") if doc_id else []

        processing_time = (time() - start_time) * 1000

        return {
            "entities": [e.__dict__ for e in entities],
            "dates": [d.__dict__ for d in dates],
            "locations": locations,
            "relationships": [r.__dict__ for r in relationships],
            "chunks": [c.__dict__ for c in chunks],
            "total_entities": len(entities),
            "total_chunks": len(chunks),
            "processing_time_ms": processing_time,
        }

    async def document_owner(self, document_id: str) -> UUID:
        db = self._frame.get_service("database")
        row = await db.fetch_one(
            "SELECT tenant_id FROM arkham_frame.documents WHERE id=:id",
            {"id": document_id},
        )
        current = get_current_tenant_id()
        if not row or not row["tenant_id"] or (current and str(current) != str(row["tenant_id"])):
            raise FileNotFoundError("Document unavailable")
        return UUID(str(row["tenant_id"]))

    async def index_local_text(self, document_id: str) -> dict:
        """Index team uploads without models, optional extractors or downstream events."""
        owner = await self.document_owner(document_id)
        if owner != get_current_tenant_id():
            raise FileNotFoundError("Document unavailable")
        documents = self._frame.get_service("documents")
        chunks = []
        chunker = TextChunker(chunk_size=2048, overlap=80, method="fixed")
        for page in await documents.get_document_pages(document_id):
            for chunk in chunker.chunk_text(page.text or "", document_id, page.page_number):
                chunk.chunk_index = len(chunks)
                chunks.append(chunk)
        count, _ = await self._save_chunks(document_id, chunks, documents, notify=False)
        return {"chunks_saved": count, "total_chunks": len(chunks)}

    async def parse_document(self, document_id: str, save_chunks: bool = True) -> dict:
        """Parse in the document's organization, including work dispatched after a request ends."""
        if not self._frame.get_service("documents"):
            raise RuntimeError("Document service not available")
        lock = self._parse_locks.setdefault(document_id, asyncio.Lock())
        async with lock:
            owner = await self.document_owner(document_id)
            previous = get_current_tenant_id()
            set_current_tenant_id(owner)
            try:
                result = await self._parse_pages(document_id, save_chunks)
                bus = self._frame.get_service("events")
                if save_chunks and bus and result.get("pages_processed"):
                    await self._notify(
                        "parse.document.completed",
                        {
                            "document_id": document_id,
                            "tenant_id": str(owner),
                            "entities": result["total_entities"],
                            "chunks": result["total_chunks"],
                            "chunks_saved": result["chunks_saved"],
                            "entities_saved": result["entities_saved"],
                            "chunk_ids": result["chunk_ids"],
                            "entity_ids": result["entity_ids"],
                            "output_ids": result["chunk_ids"],
                            "output_table": "arkham_document_chunks",
                        },
                        source="parse-shard",
                    )
                return result
            finally:
                set_current_tenant_id(previous)

    async def _parse_pages(self, document_id: str, save_chunks: bool) -> dict:
        from time import time

        start_time = time()

        # Get document text from document service
        doc_service = self._frame.get_service("documents")
        if not doc_service:
            raise RuntimeError("Document service not available")

        # Get all pages for the document
        pages = await doc_service.get_document_pages(document_id)

        if not any(page.text and page.text.strip() for page in pages):
            logger.warning(f"No pages found for document {document_id}")
            return {
                "document_id": document_id,
                "entities": [],
                "dates": [],
                "chunks": [],
                "total_entities": 0,
                "total_chunks": 0,
                "processing_time_ms": 0,
            }

        # Combine all page text
        all_entities = []
        all_chunks = []
        all_dates = []
        all_relationships = []

        metadata_error = None
        for page in pages:
            if not page.text:
                continue

            try:
                # Extract entities from this page
                entities = self.ner_extractor.extract(page.text, document_id)
                for entity in entities:
                    entity.page_number = page.page_number
                all_entities.extend(entities)

                # Extract dates
                dates = self.date_extractor.extract(page.text, document_id)
                all_dates.extend(dates)

                # Extract relationships
                relationships = self.relation_extractor.extract(page.text, entities, document_id)
                all_relationships.extend(relationships)
            except Exception:
                logger.exception("Optional extraction failed for %s page %s", document_id, page.page_number)
                metadata_error = "Indexed text. Entity, relationship or date extraction was incomplete."

            # Chunk this page's text
            chunks = self.chunker.chunk_text(page.text, document_id, page.page_number)
            for chunk in chunks:
                chunk.chunk_index = len(all_chunks)
                all_chunks.append(chunk)

        # Save chunks to database if requested
        chunks_saved = 0
        chunk_ids = []
        if save_chunks:
            chunks_saved, chunk_ids = await self._save_chunks(document_id, all_chunks, doc_service)

        # Save entities to database via EntityService
        entities_saved = 0
        entity_ids = []
        entity_service = self._frame.get_service("entities")
        if save_chunks and entity_service and not metadata_error:
            try:
                entities_saved, entity_ids = await self._save_entities(document_id, all_entities, entity_service)
            except Exception:
                logger.exception("Could not save entities for %s", document_id)
                metadata_error = "Indexed text. Saving entity data failed."

        # Emit entity extraction event for Entities shard to process
        event_bus = self._frame.get_service("events")
        if save_chunks and event_bus and not metadata_error:
            entity_data = []
            for entity in all_entities:
                entity_type_val = entity.entity_type.value if hasattr(entity.entity_type, 'value') else str(entity.entity_type)
                entity_data.append({
                    "text": entity.text,
                    "page_number": entity.page_number,
                    "entity_type": entity_type_val,
                    "start_offset": getattr(entity, 'start_char', 0),
                    "end_offset": getattr(entity, 'end_char', 0),
                    "confidence": getattr(entity, 'confidence', 0.85),
                    "sentence": getattr(entity, 'sentence', None),
                })
            await self._notify(
                "parse.entity.extracted",
                {
                    "document_id": document_id,
                    "complete": True,
                    "tenant_id": str(get_current_tenant_id()),
                    "entities": entity_data,
                },
                source="parse-shard",
            )
            logger.debug(f"Emitted parse.entity.extracted event with {len(entity_data)} entities")

        # Emit relationship extraction event for Entities shard to process
        if save_chunks and event_bus and not metadata_error:
            relationship_data = []
            for rel in all_relationships:
                relationship_data.append({
                    "source_entity": rel.source_entity_id,
                    "target_entity": rel.target_entity_id,
                    "relation_type": rel.relation_type,
                    "confidence": rel.confidence,
                    "evidence_text": rel.evidence_text,
                })
            await self._notify(
                "parse.relationships.extracted",
                {
                    "document_id": document_id,
                    "complete": True,
                    "tenant_id": str(get_current_tenant_id()),
                    "relationships": relationship_data,
                },
                source="parse-shard",
            )
            logger.debug(f"Emitted parse.relationships.extracted event with {len(relationship_data)} relationships")

        processing_time = (time() - start_time) * 1000

        logger.info(
            f"Parsed document {document_id}: {len(all_entities)} entities ({entities_saved} saved), "
            f"{len(all_chunks)} chunks ({chunks_saved} saved)"
        )

        return {
            "document_id": document_id,
            "entities": [e.__dict__ for e in all_entities],
            "dates": [d.__dict__ for d in all_dates],
            "relationships": [r.__dict__ for r in all_relationships],
            "chunks": [c.__dict__ for c in all_chunks],
            "total_entities": len(all_entities),
            "total_chunks": len(all_chunks),
            "chunks_saved": chunks_saved,
            "entities_saved": entities_saved,
            "chunk_ids": chunk_ids,  # For provenance tracking
            "entity_ids": entity_ids,  # For provenance tracking
            "pages_processed": len(pages),
            "metadata_warning": metadata_error,
            "processing_time_ms": processing_time,
        }

    async def _save_chunks(self, document_id: str, chunks: list, doc_service, *, notify=True) -> tuple[int, list[str]]:
        """
        Save chunks to the database.

        Args:
            document_id: Document ID
            chunks: List of TextChunk objects
            doc_service: Document service instance

        Returns:
            Tuple of (number of chunks saved, list of chunk IDs)
        """
        chunk_ids = await doc_service.replace_document_chunks(document_id, [
            {
                "chunk_index": chunk.chunk_index, "text": chunk.text,
                "start_char": chunk.char_start, "end_char": chunk.char_end,
                "page_number": chunk.page_number, "token_count": chunk.token_count,
                "metadata": {"chunk_method": chunk.chunk_method, "original_id": chunk.id},
            }
            for chunk in chunks
        ])
        saved_count = len(chunk_ids)
        for chunk, saved_id in zip(chunks, chunk_ids):
            chunk.id = saved_id

        # Emit chunk creation events for provenance tracking
        if chunk_ids and notify:
            event_bus = self._frame.get_service("events")
            if event_bus:
                # Emit batch event with all chunk IDs
                await self._notify(
                    "chunks.batch.created",
                    {
                        "document_id": document_id,
                        "chunk_ids": chunk_ids,
                        "count": len(chunk_ids),
                    },
                    source="parse-shard",
                )
                # Also emit individual created events for each chunk (for provenance artifact creation)
                for chunk_id in chunk_ids:
                    await self._notify(
                        "chunks.chunk.created",
                        {
                            "id": chunk_id,
                            "chunk_id": chunk_id,
                            "document_id": document_id,
                        },
                        source="parse-shard",
                    )

        return saved_count, chunk_ids

    async def _save_entities(self, document_id: str, entities: list, entity_service) -> tuple[int, list[str]]:
        """
        Save extracted entities to the database via EntityService.

        Args:
            document_id: Document ID
            entities: List of EntityMention objects from NER extractor
            entity_service: Entity service instance from Frame

        Returns:
            Tuple of (number of entities saved, list of entity IDs)
        """
        # Map parse shard EntityType to Frame EntityType
        from arkham_frame.services.entities import EntityType as FrameEntityType

        type_mapping = {
            "PERSON": FrameEntityType.PERSON,
            "ORG": FrameEntityType.ORGANIZATION,
            "GPE": FrameEntityType.LOCATION,
            "LOC": FrameEntityType.LOCATION,
            "FAC": FrameEntityType.LOCATION,
            "DATE": FrameEntityType.DATE,
            "TIME": FrameEntityType.DATE,
            "MONEY": FrameEntityType.MONEY,
            "PERCENT": FrameEntityType.OTHER,
            "PRODUCT": FrameEntityType.PRODUCT,
            "EVENT": FrameEntityType.EVENT,
            "LAW": FrameEntityType.DOCUMENT,
            "LANGUAGE": FrameEntityType.CONCEPT,
            "NORP": FrameEntityType.ORGANIZATION,
            "CARDINAL": FrameEntityType.OTHER,
            "ORDINAL": FrameEntityType.OTHER,
            "QUANTITY": FrameEntityType.OTHER,
            "WORK_OF_ART": FrameEntityType.DOCUMENT,
            "OTHER": FrameEntityType.OTHER,
        }

        mentions = []
        for entity in entities:
            kind = getattr(entity.entity_type, "value", entity.entity_type)
            mentions.append({
                "text": entity.text,
                "entity_type": type_mapping.get(kind, FrameEntityType.OTHER).value,
                "chunk_id": entity.source_chunk_id,
                "start_offset": entity.start_char,
                "end_offset": entity.end_char,
                "confidence": entity.confidence,
                "metadata": {
                    "source": "parse-shard", "sentence": entity.sentence,
                    "page_number": entity.page_number,
                },
            })
        entity_ids = await entity_service.replace_parsed_mentions(document_id, mentions)
        saved_count = len(entity_ids)

        # Emit entity creation events for provenance tracking
        if entity_ids:
            event_bus = self._frame.get_service("events")
            if event_bus:
                # Emit batch event with all entity IDs
                await self._notify(
                    "entities.batch.created",
                    {
                        "document_id": document_id,
                        "entity_ids": entity_ids,
                        "count": len(entity_ids),
                    },
                    source="parse-shard",
                )
                # Also emit individual created events for each entity (for provenance artifact creation)
                for entity_id in entity_ids:
                    await self._notify(
                        "entities.entity.created",
                        {
                            "id": entity_id,
                            "entity_id": entity_id,
                            "document_id": document_id,
                        },
                        source="parse-shard",
                    )

        return saved_count, entity_ids
