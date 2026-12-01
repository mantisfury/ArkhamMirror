"""Tenant-scoped data sources for generated reports."""

from datetime import datetime, timezone

from .models import Report, ReportType


class ReportInputError(ValueError):
    """An actionable report error safe to return to the caller."""


# Only identifiers from this map can be interpolated into SQL. Optional shards
# may be absent, or an older installation may lack a tenant column.
_SUMMARY_TABLES = {
    "documents": ("arkham_frame", "documents"),
    "entities": ("public", "arkham_entities"),
    "claims": ("public", "arkham_claims"),
    "contradictions": ("arkham_contradictions", "contradictions"),
    "anomalies": ("public", "arkham_anomalies"),
    "timeline_events": ("public", "arkham_timeline_events"),
}


async def _summary(db, tenant):
    columns = await db.fetch_all(
        """SELECT table_schema, table_name FROM information_schema.columns
           WHERE column_name = 'tenant_id' AND table_schema IN ('public', 'arkham_frame', 'arkham_contradictions')"""
    )
    available = {(row["table_schema"], row["table_name"]) for row in columns}
    summary = {}
    for key, (schema, table) in _SUMMARY_TABLES.items():
        if (schema, table) not in available:
            summary[key] = {"total": "Unavailable"}
            continue
        row = await db.fetch_one(
            f"SELECT COUNT(*) AS total FROM {schema}.{table} WHERE tenant_id = :tenant_id",
            tenant,
        )
        summary[key] = {"total": row["total"]}
    return summary


async def _entity_profile(db, tenant, entity_id):
    if not isinstance(entity_id, str) or not entity_id:
        raise ReportInputError("An entity ID is required.")
    params = {**tenant, "entity_id": entity_id}
    entity = await db.fetch_one(
        """SELECT id, LEFT(name, 2048) AS name, LEFT(entity_type, 100) AS entity_type
           FROM public.arkham_entities WHERE id = :entity_id AND tenant_id = :tenant_id""", params,
    )
    if entity is None:
        raise ReportInputError("Entity not found.")
    relationships = await db.fetch_all(
        """SELECT LEFT(r.relationship_type, 100) AS relationship_type, LEFT(other.name, 2048) AS target_name
           FROM public.arkham_entity_relationships r JOIN public.arkham_entities other
             ON other.id = CASE WHEN r.source_id = :entity_id THEN r.target_id ELSE r.source_id END
             AND other.tenant_id = r.tenant_id
           WHERE r.tenant_id = :tenant_id AND (r.source_id = :entity_id OR r.target_id = :entity_id)
           ORDER BY r.id LIMIT 100""", params,
    )
    claims = await db.fetch_all(
        """SELECT id, LEFT(text, 2048) AS text FROM public.arkham_claims
           WHERE tenant_id = :tenant_id AND CAST(entity_ids AS jsonb) @> jsonb_build_array(CAST(:entity_id AS text))
           ORDER BY id LIMIT 20""", params,
    )
    return {"entity": entity, "relationships": relationships, "claims": claims}


def _limit(value, default):
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 250:
        raise ReportInputError("The report limit must be a whole number between 1 and 250.")
    return value


def _date(value):
    try:
        date = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError):
        raise ReportInputError("Timeline dates must use ISO 8601 format.") from None
    return date.astimezone(timezone.utc).replace(tzinfo=None) if date.tzinfo else date


async def _timeline(db, tenant, options):
    params = {**tenant, "limit": _limit(options.get("limit"), 100)}
    where = "WHERE tenant_id = :tenant_id"
    if options.get("start_date"):
        where += " AND date_start >= :start_date"
        params["start_date"] = _date(options["start_date"])
    if options.get("end_date"):
        where += " AND date_start <= :end_date"
        params["end_date"] = _date(options["end_date"])
    events = await db.fetch_all(
        f"""SELECT id, date_start, LEFT(text, 2048) AS text, LEFT(event_type, 100) AS event_type
            FROM public.arkham_timeline_events {where} ORDER BY date_start, id LIMIT :limit""", params,
    )
    stats = await db.fetch_one(f"SELECT COUNT(*) AS total_events FROM public.arkham_timeline_events {where}", params)
    conflicts = await db.fetch_all(
        """SELECT id, LEFT(description, 2048) AS description FROM public.arkham_timeline_conflicts
           WHERE tenant_id = :tenant_id ORDER BY id LIMIT 100""", tenant,
    )
    return {"events": events, "stats": stats, "conflicts": conflicts}


async def _contradictions(db, tenant, options):
    params = {**tenant, "limit": _limit(options.get("limit"), 50)}
    where = "WHERE tenant_id = :tenant_id"
    if options.get("status"):
        if not isinstance(options["status"], str):
            raise ReportInputError("Contradiction status must be text.")
        where += " AND status = :status"
        params["status"] = options["status"]
    rows = await db.fetch_all(
        f"""SELECT id, LEFT(status, 100) AS status, LEFT(severity, 100) AS severity,
                   LEFT(contradiction_type, 100) AS contradiction_type,
                   LEFT(claim_a, 2048) AS claim_a, LEFT(claim_b, 2048) AS claim_b
            FROM arkham_contradictions.contradictions {where} ORDER BY id LIMIT :limit""", params,
    )
    stats = await db.fetch_one(f"SELECT COUNT(*) AS total FROM arkham_contradictions.contradictions {where}", params)
    return {"contradictions": rows, "stats": stats}


async def _ach(db, tenant, matrix_id):
    fields = "id, LEFT(title, 2048) AS title, LEFT(description, 2048) AS description, LEFT(status, 100) AS status"
    if not matrix_id:
        rows = await db.fetch_all(
            f"SELECT {fields} FROM arkham_ach.matrices WHERE tenant_id = :tenant_id ORDER BY id LIMIT 100", tenant
        )
        return {"matrices": rows}
    if not isinstance(matrix_id, str):
        raise ReportInputError("The matrix ID must be text.")
    params = {**tenant, "matrix_id": matrix_id}
    matrix = await db.fetch_one(
        f"SELECT {fields} FROM arkham_ach.matrices WHERE tenant_id = :tenant_id AND id = :matrix_id", params
    )
    if matrix is None:
        raise ReportInputError("Matrix not found.")
    where = "WHERE tenant_id = :tenant_id AND matrix_id = :matrix_id ORDER BY id LIMIT 250"
    return {
        "matrix": matrix,
        "hypotheses": await db.fetch_all(f"SELECT id, LEFT(title, 2048) AS title FROM arkham_ach.hypotheses {where}", params),
        "evidence": await db.fetch_all(f"SELECT id, LEFT(description, 2048) AS description FROM arkham_ach.evidence {where}", params),
        "ratings": await db.fetch_all(
            """SELECT r.id, r.hypothesis_id, r.evidence_id, LEFT(r.rating, 100) AS rating
               FROM arkham_ach.ratings r
               JOIN arkham_ach.hypotheses h ON h.id = r.hypothesis_id AND h.matrix_id = r.matrix_id AND h.tenant_id = r.tenant_id
               JOIN arkham_ach.evidence e ON e.id = r.evidence_id AND e.matrix_id = r.matrix_id AND e.tenant_id = r.tenant_id
               WHERE r.tenant_id = :tenant_id AND r.matrix_id = :matrix_id ORDER BY r.id LIMIT 250""", params,
        ),
    }


async def fetch_report_content(db, tenant_id: str, report: Report):
    tenant = {"tenant_id": tenant_id}
    params = report.parameters
    if report.report_type == ReportType.CUSTOM and params.get("from_shared_template"):
        content, name = params.get("rendered_content"), params.get("shared_template_name", "")
        if not isinstance(content, str) or not isinstance(name, str):
            raise ReportInputError("Shared template content and name must be text.")
        return {"rendered_content": content, "template_name": name}
    if report.report_type in (ReportType.SUMMARY, ReportType.CUSTOM):
        return await _summary(db, tenant)
    if report.report_type == ReportType.ENTITY_PROFILE:
        return await _entity_profile(db, tenant, params.get("entity_id"))
    if report.report_type == ReportType.TIMELINE:
        return await _timeline(db, tenant, params)
    if report.report_type == ReportType.CONTRADICTION:
        return await _contradictions(db, tenant, params)
    if report.report_type == ReportType.ACH_ANALYSIS:
        return await _ach(db, tenant, params.get("matrix_id"))
    raise ReportInputError("Unsupported report type.")
