"""Text chunking for embeddings."""

import logging
import re
from collections.abc import Iterator
from itertools import chain
from typing import List
from uuid import uuid4

from .models import TextChunk

logger = logging.getLogger(__name__)


class TextChunker:
    """
    Chunk text into embedding-ready segments.

    Strategies:
    - Fixed size: Split at N characters/tokens
    - Sentence-based: Split at sentence boundaries
    - Semantic: Split at topic changes (requires analysis)
    """

    def __init__(
        self,
        chunk_size: int = 500,
        overlap: int = 50,
        method: str = "fixed",
    ):
        """
        Initialize chunker.

        Args:
            chunk_size: Target chunk size in characters
            overlap: Overlap for the fixed-size strategy
            method: Chunking method (fixed, sentence, semantic)
        """
        if chunk_size <= 0 or overlap < 0:
            raise ValueError("Chunk size must be positive and overlap nonnegative")
        self.chunk_size = chunk_size
        self.overlap = overlap
        self.method = method

    def chunk_text(
        self,
        text: str,
        document_id: str,
        page_number: int | None = None,
    ) -> List[TextChunk]:
        """
        Chunk text into segments.

        Args:
            text: Text to chunk
            document_id: Source document ID
            page_number: Source page number

        Returns:
            List of text chunks
        """
        if self.method == "sentence":
            return self._chunk_by_sentences(text, document_id, page_number)
        elif self.method == "semantic":
            return self._chunk_semantic(text, document_id, page_number)
        else:
            return self._chunk_fixed(text, document_id, page_number)

    def _chunk_fixed(
        self,
        text: str,
        document_id: str,
        page_number: int | None = None,
    ) -> List[TextChunk]:
        """
        Chunk text at fixed character intervals.

        Args:
            text: Text to chunk
            document_id: Source document ID
            page_number: Source page number

        Returns:
            List of text chunks
        """
        chunks = []
        text_len = len(text)
        chunk_index = 0

        # Ensure step is at least 1 to prevent infinite loops
        step = max(1, self.chunk_size - self.overlap)

        i = 0
        while i < text_len:
            chunk_end = min(i + self.chunk_size, text_len)
            chunk_text = text[i:chunk_end]

            chunk = TextChunk(
                id=str(uuid4()),
                text=chunk_text,
                chunk_index=chunk_index,
                document_id=document_id,
                page_number=page_number,
                chunk_method="fixed",
                char_start=i,
                char_end=chunk_end,
                token_count=len(chunk_text.split()),
            )
            chunks.append(chunk)

            chunk_index += 1
            i += step

        logger.debug(f"Created {len(chunks)} fixed chunks")
        return chunks

    def _sentence_spans(self, text: str) -> Iterator[tuple[int, int]]:
        """Yield bounded, half-open intervals in the original page.

        Keep sentence punctuation. Where a sentence exceeds the character
        limit (common with OCR), break at whitespace, splitting a token
        only if the token itself is too long.
        """
        separators = re.finditer(r"(?<=[.!?])\s+(?=[A-Z])|(?<=[.!?])\s*(?=\n)", text)
        bounds = ((match.start(), match.end()) for match in separators)
        start = 0
        for stop, next_start in chain(bounds, [(len(text), len(text))]):
            while start < stop:
                while start < stop and text[start].isspace():
                    start += 1
                if start == stop:
                    break
                end = min(start + self.chunk_size, stop)
                if end < stop and not text[end].isspace():
                    split = end
                    while split > start and not text[split].isspace():
                        split -= 1
                    if split > start:
                        end = split
                while text[end - 1].isspace():
                    end -= 1
                yield start, end
                start = end
            start = next_start

    def _pack_spans(
        self,
        text: str,
        document_id: str,
        page_number: int | None,
        spans: list[tuple[int, int]],
        topic_breaks: set[int] | None = None,
    ) -> List[TextChunk]:
        """Join adjacent spans by slicing the page, preserving internal whitespace."""
        chunks = []
        if not spans:
            return chunks
        first = 0
        for i, (_, end) in enumerate(spans):
            start = spans[first][0]
            topic_end = (topic_breaks is not None and i in topic_breaks
                         and end - start >= self.chunk_size // 3)
            if (not topic_end and i + 1 < len(spans)
                    and spans[i + 1][1] - start <= self.chunk_size):
                continue
            body = text[start:end]
            chunks.append(TextChunk(
                id=str(uuid4()), text=body, chunk_index=len(chunks),
                document_id=document_id, page_number=page_number,
                chunk_method="semantic" if topic_breaks is not None else "sentence",
                char_start=start, char_end=end, token_count=len(body.split()),
            ))
            first = i + 1
        return chunks

    def _chunk_by_sentences(
        self,
        text: str,
        document_id: str,
        page_number: int | None = None,
    ) -> List[TextChunk]:
        return self._pack_spans(text, document_id, page_number, list(self._sentence_spans(text)))

    def _chunk_semantic(
        self,
        text: str,
        document_id: str,
        page_number: int | None = None,
    ) -> List[TextChunk]:
        """
        Chunk text at semantic boundaries (topic changes).

        Uses sentence embeddings to detect topic shifts by measuring
        cosine similarity between adjacent sentence groups. When similarity
        drops below a threshold, a new chunk is started.

        Args:
            text: Text to chunk
            document_id: Source document ID
            page_number: Source page number

        Returns:
            List of text chunks
        """
        spans = list(self._sentence_spans(text))
        if len(spans) < 3:
            return self._pack_spans(text, document_id, page_number, spans)

        sentences = [text[start:end] for start, end in spans]
        embeddings = self._get_sentence_embeddings(sentences)
        if embeddings is None:
            return self._pack_spans(text, document_id, page_number, spans)

        import numpy as np

        # Calculate similarity between adjacent sentence windows
        # Use a sliding window of 2 sentences for comparison
        window_size = 2
        similarities = []

        for i in range(len(sentences) - window_size):
            # Get embeddings for current window and next window
            current_window = embeddings[i:i + window_size]
            next_window = embeddings[i + 1:i + 1 + window_size]

            # Calculate mean embedding for each window
            current_mean = np.mean(current_window, axis=0)
            next_mean = np.mean(next_window, axis=0)

            # Cosine similarity
            similarity = np.dot(current_mean, next_mean) / (
                np.linalg.norm(current_mean) * np.linalg.norm(next_mean) + 1e-8
            )
            similarities.append(similarity)

        # Find breakpoints where similarity drops significantly
        # Use adaptive threshold based on distribution
        if similarities:
            mean_sim = np.mean(similarities)
            std_sim = np.std(similarities)
            threshold = mean_sim - std_sim  # Break at significant drops
            threshold = max(threshold, 0.5)  # Minimum threshold
        else:
            threshold = 0.7

        breaks = {i for i, similarity in enumerate(similarities) if similarity < threshold}
        return self._pack_spans(text, document_id, page_number, spans, breaks)

    def _get_sentence_embeddings(self, sentences: List[str]) -> "np.ndarray | None":
        """
        Get embeddings for sentences using available embedding model.

        Args:
            sentences: List of sentences to embed

        Returns:
            numpy array of embeddings or None if not available
        """
        try:
            # Try to use sentence-transformers if available
            from sentence_transformers import SentenceTransformer
            import numpy as np

            # Use a lightweight model for chunking
            # This is cached after first load
            if not hasattr(self, '_embed_model'):
                try:
                    self._embed_model = SentenceTransformer('all-MiniLM-L6-v2')
                except Exception as e:
                    logger.warning(f"Could not load embedding model: {e}")
                    self._embed_model = None

            if self._embed_model is None:
                return None

            embeddings = self._embed_model.encode(sentences, show_progress_bar=False)
            return np.array(embeddings)

        except ImportError:
            logger.debug("sentence-transformers not available for semantic chunking")
            return None
        except Exception as e:
            logger.warning(f"Error getting embeddings: {e}")
            return None
