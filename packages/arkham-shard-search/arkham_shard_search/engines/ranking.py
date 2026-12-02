"""Rank the current case's matching chunks before slicing a page."""

from arkham_frame.middleware.tenant import get_current_tenant_id

from arkham_frame.services.vectors import DOCUMENT_VECTORS_CTE

from ..models import SearchResultItem, SortBy, SortOrder


class ResultPage(list):
    """A page also usable by callers expecting a list of hits."""

    def __init__(self, total=0, warning=None):
        super().__init__()
        self.total = total
        self.warning = warning


# Retrying OCR or parsing can leave earlier chunks in storage. Never show
# these as current evidence until indexing has completed successfully.
READY = "coalesce(d.status, '') NOT IN ('failed', 'processing')"


def unavailable_count(where):
    """Count skipped documents without consulting the possibly stale text."""
    return f"""(SELECT count(*) FROM arkham_frame.documents d WHERE {where}
                AND (NOT ({READY}) OR NOT EXISTS (
                    SELECT FROM arkham_frame.chunks c WHERE c.document_id=d.id
                )))"""


def availability_warning(count):
    if not count:
        return None
    noun = "document is" if count == 1 else "documents are"
    return (f"{count} {noun} excluded from search because processing failed, is still running, "
            "or produced no passages. Check the status in Documents.")


def combine_warnings(*warnings):
    return " ".join(w for w in warnings if w) or None


def document_scope(filters, project_id=None):
    """Apply filters to live document metadata, even for indexes containing only IDs."""
    params = {"owner": get_current_tenant_id()}
    conditions = ["d.tenant_id = :owner"]
    if project_id:
        conditions.append("d.project_id = :project")
        params["project"] = project_id
    if filters:
        if filters.file_types:
            conditions.append("""(lower(d.mime_type) = ANY(:types)
                OR lower(substring(d.filename from '[.]([^.]+)$')) = ANY(:types))""")
            params["types"] = [t.lower().lstrip(".") for t in filters.file_types]
        if filters.project_ids:
            conditions.append("d.project_id = ANY(:projects)")
            params["projects"] = filters.project_ids
        if filters.tags:
            conditions.append("(d.metadata->'tags') ?| CAST(:tags AS text[])")
            params["tags"] = filters.tags
        if filters.entity_types:
            conditions.append("""EXISTS (SELECT FROM arkham_frame.entities m
                WHERE m.document_id=d.id AND m.entity_type=ANY(:entity_types))""")
            params["entity_types"] = [
                "ORGANIZATION" if t.upper() == "ORG" else t.upper() for t in filters.entity_types
            ]
        if filters.entity_ids:
            conditions.append("""EXISTS (SELECT FROM arkham_entity_mentions m
                WHERE m.document_id=d.id AND m.tenant_id=d.tenant_id AND m.entity_id=ANY(:entities))""")
            params["entities"] = filters.entity_ids
        if filters.date_range:
            if filters.date_range.start:
                conditions.append("d.created_at >= :start")
                params["start"] = filters.date_range.start
            if filters.date_range.end:
                conditions.append("d.created_at <= :end")
                params["end"] = filters.date_range.end
    return " AND ".join(conditions), params


# BM25 term and document frequencies are calculated within the selected corpus.
# Re-ranking an arbitrary SQL LIMIT before sorting drops matches and repeats pages.
_KEYWORD = """
    tokenized AS (
        SELECT c.id, regexp_split_to_array(lower(c.text), :token_pattern) AS words
        FROM selected c
    ), corpus AS (
        SELECT count(*) AS n, avg(cardinality(words)) AS avg_len FROM tokenized
    ), frequencies AS (
        SELECT id, term, cardinality(words) AS dl,
               cardinality(words) - cardinality(array_remove(words, term)) AS tf,
               count(*) OVER (PARTITION BY term) AS df
        FROM tokenized CROSS JOIN unnest(CAST(:terms AS text[])) AS term
        WHERE term = ANY(words)
    ), bm25 AS (
        SELECT id, sum(ln(1 + (n-df+0.5)/(df+0.5)) * (2.5*tf)
                         / (tf + 1.5*(0.25+0.75*dl/avg_len))) AS raw
        FROM frequencies CROSS JOIN corpus GROUP BY id
    ), keyword AS (
        SELECT id, raw / max(raw) OVER () AS score FROM bm25
    )
"""


async def ranked_page(db, query, project_id=None, keyword=None, vector=None, similar_to=None, warning=None, model=None):
    """Combine BM25 and cosine ranks over the full filtered corpus inside PostgreSQL."""
    where, params = document_scope(query.filters, project_id)
    params.update(limit=query.limit, offset=query.offset,
                  minimum=query.filters.min_score if query.filters else 0.0)
    ctes = [f"""selected AS (
        SELECT c.id, c.document_id, c.text, c.page_number,
               coalesce(nullif(d.metadata->>'title',''), d.filename) AS filename, d.created_at,
               d.mime_type, d.project_id, d.tenant_id
        FROM arkham_frame.chunks c JOIN arkham_frame.documents d ON c.document_id=d.id
        WHERE {where} AND {READY}
    )"""]
    terms = sorted(set(keyword.bm25.tokenize(query.query))) if keyword else []
    if terms:
        ctes.append(_KEYWORD)
        params["terms"] = terms
        params["token_pattern"] = "[^[:alnum:]_]+"
    if vector or similar_to:
        ctes.append(DOCUMENT_VECTORS_CTE)
        if similar_to:
            params["source"] = similar_to
            ctes.append("""target AS (
                SELECT embedding, payload->>'model' AS model FROM indexed
                WHERE document_id=:source ORDER BY id LIMIT 1
            )""")
        else:
            params["vector"] = str(vector)
            params["model"] = model
            ctes.append("target AS (SELECT CAST(:vector AS vector) AS embedding, CAST(:model AS text) AS model)")
        exclude = "AND e.document_id <> :source" if similar_to else ""
        ctes.append(f"""semantic AS (
            SELECT e.id, 1 - (e.embedding <=> t.embedding) AS score
            FROM indexed e CROSS JOIN target t
            WHERE vector_dims(e.embedding)=vector_dims(t.embedding) {exclude}
              AND (t.model IS NULL OR e.payload->>'model' IS NULL OR e.payload->>'model'=t.model)
              AND vector_norm(e.embedding)>0 AND vector_norm(t.embedding)>0
        )""")
    if terms and vector:
        total = query.semantic_weight + query.keyword_weight
        sw = query.semantic_weight / total if total else 0.5
        params.update(sw=sw, kw=1-sw)
        # Multiply by 61 so a top hit in both lists has score 1.
        ctes.append("""scores AS (
            SELECT id, sum(contribution) AS score FROM (
                SELECT id, :sw * 61.0 / (60+row_number() OVER (ORDER BY score DESC, id)) AS contribution
                FROM semantic
                UNION ALL
                SELECT id, CASE WHEN NOT EXISTS (SELECT FROM semantic) THEN score
                       ELSE :kw * 61.0 / (60+row_number() OVER (ORDER BY score DESC, id)) END
                FROM keyword
            ) parts GROUP BY id
        )""")
    elif vector or similar_to:
        ctes.append("scores AS (SELECT * FROM semantic)")
    elif terms:
        ctes.append("scores AS (SELECT * FROM keyword)")
    else:
        row = await db.fetch_one(f"SELECT {unavailable_count(where)} AS n", params)
        return ResultPage(warning=combine_warnings(warning, availability_warning(row["n"])))

    order = {SortBy.TITLE: "filename", SortBy.DATE: "created_at"}.get(query.sort_by, "score")
    direction = "ASC" if query.sort_order == SortOrder.ASC else "DESC"
    ctes.append("""hits AS (
        SELECT selected.*, scores.score FROM selected JOIN scores USING(id)
        WHERE scores.score >= :minimum
    )""")
    missing = "(SELECT count(*) FROM selected) - (SELECT count(*) FROM semantic)" if vector else "0"
    sql = "WITH " + ", ".join(ctes) + f"""
        SELECT n.total, {missing} AS missing, {unavailable_count(where)} AS unavailable, page.*
        FROM (SELECT count(*) AS total FROM hits) n
        LEFT JOIN (SELECT * FROM hits ORDER BY {order} {direction}, id
                   LIMIT :limit OFFSET :offset) page ON true
        ORDER BY {order} {direction}, id
    """
    rows = await db.fetch_all(sql, params)
    if rows and rows[0].get("missing", 0):
        warning = combine_warnings(
            warning, f"{rows[0]['missing']} chunks have no compatible embeddings in this search. "
            "Use keyword search or re-embed these documents.",
        )
    if rows:
        warning = combine_warnings(warning, availability_warning(rows[0].get("unavailable", 0)))
    page = ResultPage(int(rows[0]["total"]) if rows else 0, warning)
    for row in rows:
        if row["id"] is None:
            continue
        page.append(SearchResultItem(
            doc_id=row["document_id"], chunk_id=row["id"], title=row["filename"],
            excerpt=row["text"][:1500], score=float(row["score"]), file_type=row["mime_type"],
            created_at=row["created_at"], page_number=row["page_number"],
            project_ids=[row["project_id"]] if row["project_id"] else [],
            highlights=keyword._extract_highlights(row["text"], query.query) if keyword else [],
        ))
    return page
