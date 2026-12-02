"""Keyword search engine using BM25 ranking."""

import logging
import math
import re
from .ranking import document_scope, ranked_page
from collections import Counter

from ..models import SearchQuery, SearchResultItem

logger = logging.getLogger(__name__)


class BM25Scorer:
    """
    BM25 scoring implementation for keyword search.

    BM25 (Best Matching 25) is a ranking function used by search engines
    to rank matching documents according to their relevance to a given query.

    Formula:
        score(D,Q) = sum over terms t in Q:
            IDF(t) * (f(t,D) * (k1 + 1)) / (f(t,D) + k1 * (1 - b + b * |D|/avgdl))

    Where:
        - f(t,D) = term frequency of t in D
        - |D| = document length
        - avgdl = average document length
        - k1 = term frequency saturation parameter (default: 1.5)
        - b = length normalization parameter (default: 0.75)
    """

    def __init__(self, k1: float = 1.5, b: float = 0.75):
        """
        Initialize BM25 scorer.

        Args:
            k1: Term frequency saturation (1.2-2.0 typical, higher = more weight on TF)
            b: Length normalization (0-1, higher = more penalty for long docs)
        """
        self.k1 = k1
        self.b = b
        self._stop_words = {
            'a', 'an', 'and', 'are', 'as', 'at', 'be', 'by', 'for', 'from',
            'has', 'he', 'in', 'is', 'it', 'its', 'of', 'on', 'or', 'that',
            'the', 'to', 'was', 'were', 'will', 'with', 'this', 'they',
            'but', 'have', 'had', 'what', 'when', 'where', 'who', 'which',
        }

    def tokenize(self, text: str) -> list[str]:
        """
        Tokenize text into terms.

        Args:
            text: Input text

        Returns:
            List of lowercase terms (words)
        """
        # Convert to lowercase and split on non-alphanumeric
        tokens = re.findall(r'\b\w+\b', text.lower())
        # Filter out very short tokens and stop words
        return [t for t in tokens if len(t) > 1 and t not in self._stop_words]

    def compute_idf(self, term: str, doc_freq: int, total_docs: int) -> float:
        """
        Compute Inverse Document Frequency for a term.

        Uses the Robertson-Sparck Jones IDF formula:
            IDF(t) = log((N - n(t) + 0.5) / (n(t) + 0.5) + 1)

        Args:
            term: The term
            doc_freq: Number of documents containing the term
            total_docs: Total number of documents

        Returns:
            IDF score
        """
        if doc_freq == 0:
            return 0.0
        # Adding 1 prevents negative IDF for very common terms
        return math.log((total_docs - doc_freq + 0.5) / (doc_freq + 0.5) + 1)

    def score_document(
        self,
        query_terms: list[str],
        doc_tokens: list[str],
        avg_doc_length: float,
        idf_scores: dict[str, float],
    ) -> float:
        """
        Score a document for a query using BM25.

        Args:
            query_terms: Tokenized query terms
            doc_tokens: Tokenized document terms
            avg_doc_length: Average document length in corpus
            idf_scores: Pre-computed IDF scores for query terms

        Returns:
            BM25 score
        """
        doc_length = len(doc_tokens)
        if doc_length == 0:
            return 0.0

        # Count term frequencies in document
        doc_tf = Counter(doc_tokens)

        score = 0.0
        for term in query_terms:
            if term not in doc_tf:
                continue

            tf = doc_tf[term]
            idf = idf_scores.get(term, 1.0)

            # BM25 formula
            numerator = tf * (self.k1 + 1)
            denominator = tf + self.k1 * (1 - self.b + self.b * (doc_length / avg_doc_length))

            score += idf * (numerator / denominator)

        return score


class KeywordSearchEngine:
    """
    Keyword search using BM25 ranking algorithm.

    Performs text-based matching with proper BM25 relevance scoring
    for high-quality keyword search results.
    """

    def __init__(self, database_service, documents_service=None, frame=None):
        """
        Initialize keyword search engine.

        Args:
            database_service: PostgreSQL database service
            documents_service: Optional documents service for metadata
        """
        self.db = database_service
        self.documents = documents_service
        self.bm25 = BM25Scorer(k1=1.5, b=0.75)

        self.frame = frame

    @property
    def project_id(self):
        return self.frame.active_project_id if self.frame else None

    async def search(self, query: SearchQuery) -> list[SearchResultItem]:
        return await ranked_page(self.db, query, self.project_id, keyword=self)

    async def suggest(self, prefix: str, limit: int = 10) -> list[tuple[str, float]]:
        """
        Generate autocomplete suggestions.

        Args:
            prefix: Search prefix
            limit: Maximum suggestions

        Returns:
            List of (suggestion, score) tuples
        """
        logger.info(f"Autocomplete: '{prefix}' (limit={limit})")

        if not self.db or len(prefix) < 2:
            return []

        try:
            # Get document titles matching prefix
            where, params = document_scope(None, self.project_id)
            rows = await self.db.fetch_all(
                f"""
                SELECT DISTINCT filename, 1.0 as score
                FROM arkham_frame.documents d
                WHERE {where} AND LOWER(filename) LIKE :prefix
                ORDER BY filename
                LIMIT :limit
                """,
                {**params, "prefix": f"{prefix.lower()}%", "limit": limit}
            )

            return [(row["filename"], row["score"]) for row in rows]
        except Exception as e:
            logger.warning(f"Autocomplete query failed: {e}")
            return []

    def _extract_highlights(self, text: str, query: str, max_highlights: int = 3) -> list[str]:
        """
        Extract highlighted snippets from text.

        Args:
            text: Full text
            query: Search query
            max_highlights: Maximum number of highlights

        Returns:
            List of highlighted snippets
        """
        highlights = []
        query_terms = self.bm25.tokenize(query)
        text_lower = text.lower()

        # Find occurrences of each query term
        found_positions = []
        for term in query_terms:
            pos = 0
            while pos < len(text_lower):
                idx = text_lower.find(term, pos)
                if idx == -1:
                    break
                found_positions.append((idx, len(term)))
                pos = idx + len(term)

        # Sort by position and take first N unique positions
        found_positions.sort()
        seen_ranges = set()

        for idx, term_len in found_positions:
            if len(highlights) >= max_highlights:
                break

            # Check if this position overlaps with an existing highlight
            start = max(0, idx - 60)
            end = min(len(text), idx + term_len + 60)
            range_key = (start // 100, end // 100)  # Bucket ranges

            if range_key in seen_ranges:
                continue
            seen_ranges.add(range_key)

            # Extract context around match
            snippet = text[start:end]

            # Add ellipsis if needed
            if start > 0:
                snippet = "..." + snippet
            if end < len(text):
                snippet = snippet + "..."

            highlights.append(snippet)

        return highlights
