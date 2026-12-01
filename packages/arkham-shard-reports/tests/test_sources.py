"""Exercise tenant predicates and relationship joins in PostgreSQL itself."""

import json
import os
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text

from arkham_shard_reports.models import Report, ReportType
from arkham_shard_reports.sources import ReportInputError, fetch_report_content


@pytest.fixture
def source_db():
    url = os.environ.get("ARKHAM_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set ARKHAM_TEST_DATABASE_URL to a disposable PostgreSQL database")
    engine = create_engine(url)
    # All setup, fixture rows and reads share a transaction that rolls back.
    with engine.connect() as conn:
        txn = conn.begin()
        try:
            for schema in ("arkham_frame", "arkham_contradictions", "arkham_ach"):
                conn.execute(text(f"CREATE SCHEMA IF NOT EXISTS {schema}"))
            tables = {
                "arkham_frame.documents": "filename TEXT",
                "public.arkham_entities": "name TEXT, entity_type TEXT",
                "public.arkham_entity_relationships": "source_id TEXT, target_id TEXT, relationship_type TEXT",
                "public.arkham_claims": "text TEXT, entity_ids TEXT",
                "public.arkham_anomalies": "doc_id TEXT, anomaly_type TEXT",
                "public.arkham_timeline_events": "text TEXT, document_id TEXT, date_start TIMESTAMP, precision TEXT, confidence FLOAT, event_type TEXT",
                "public.arkham_timeline_conflicts": "type TEXT, severity TEXT, description TEXT",
                "arkham_contradictions.contradictions": "status TEXT, severity TEXT, contradiction_type TEXT, doc_a_id TEXT, doc_b_id TEXT, claim_a TEXT, claim_b TEXT",
                "arkham_ach.matrices": "title TEXT, description TEXT, status TEXT",
                "arkham_ach.hypotheses": "matrix_id TEXT, title TEXT",
                "arkham_ach.evidence": "matrix_id TEXT, description TEXT",
                "arkham_ach.ratings": "matrix_id TEXT, hypothesis_id TEXT, evidence_id TEXT, rating TEXT",
            }
            for table, columns in tables.items():
                conn.execute(text(f"CREATE TABLE IF NOT EXISTS {table} (id TEXT PRIMARY KEY, tenant_id UUID, {columns})"))

            class Sources:
                async def fetch_all(self, query, params=None):
                    return [dict(row) for row in conn.execute(text(query), params or {}).mappings()]

                async def fetch_one(self, query, params=None):
                    row = conn.execute(text(query), params or {}).mappings().first()
                    return None if row is None else dict(row)

            yield conn, Sources()
        finally:
            txn.rollback()
    engine.dispose()


@pytest.mark.asyncio
async def test_standard_report_sources(source_db):
    conn, db = source_db
    owner, other = str(uuid4()), str(uuid4())
    eid, foreign = uuid4().hex, uuid4().hex

    def insert(table, tenant, **row):
        values = {"tenant_id": tenant, **row}
        columns = ", ".join(values)
        params = ", ".join(":" + name for name in values)
        conn.execute(text(f"INSERT INTO {table} ({columns}) VALUES ({params})"), values)

    for tenant, ident, label in ((owner, eid, "Own record"), (other, foreign, "Other record")):
        insert("arkham_frame.documents", tenant, id=ident, filename=label)
        insert("public.arkham_entities", tenant, id=ident, name=label, entity_type="org")
        insert("public.arkham_claims", tenant, id=ident, text=label, entity_ids=json.dumps([eid]))
        insert("public.arkham_anomalies", tenant, id=ident, doc_id=ident, anomaly_type="sample")
        insert("public.arkham_timeline_events", tenant, id=ident, document_id=ident, text=label,
               date_start="2026-01-01", precision="day", confidence=1.0, event_type="event")
        insert("public.arkham_timeline_conflicts", tenant, id=ident, type="date", severity="low", description=label)
        insert("arkham_contradictions.contradictions", tenant, id=ident, doc_a_id=ident, doc_b_id=ident,
               claim_a=label, claim_b=label, status="detected", severity="low", contradiction_type="timing")
        insert("arkham_ach.matrices", tenant, id=ident, title=label, description=label, status="active")
        insert("arkham_ach.hypotheses", tenant, id=ident, matrix_id=ident, title=label)
        insert("arkham_ach.evidence", tenant, id=ident, matrix_id=ident, description=label)
        insert("arkham_ach.ratings", tenant, id=ident, matrix_id=ident, hypothesis_id=ident, evidence_id=ident, rating="C")
    insert("public.arkham_entity_relationships", owner, id=uuid4().hex, source_id=eid, target_id=foreign, relationship_type="peer")
    insert("arkham_ach.ratings", owner, id=uuid4().hex, matrix_id=eid, hypothesis_id=eid, evidence_id=foreign, rating="I")

    async def content(kind, **options):
        return await fetch_report_content(db, owner, Report(id="sample", report_type=kind, title="Review", parameters=options))

    summary = await content(ReportType.SUMMARY)
    assert len(summary) == 6 and all(item["total"] == 1 for item in summary.values())
    assert await content(ReportType.CUSTOM) == summary
    profile = await content(ReportType.ENTITY_PROFILE, entity_id=eid)
    assert profile["entity"]["name"] == "Own record" and profile["relationships"] == []
    assert [row["id"] for row in profile["claims"]] == [eid]
    timeline = await content(ReportType.TIMELINE, start_date="2025-12-01", end_date="2026-02-01")
    assert [row["id"] for row in timeline["events"]] == [eid]
    assert [row["id"] for row in timeline["conflicts"]] == [eid]
    contradictions = await content(ReportType.CONTRADICTION, status="detected")
    assert [row["id"] for row in contradictions["contradictions"]] == [eid]
    matrices = await content(ReportType.ACH_ANALYSIS)
    assert [row["id"] for row in matrices["matrices"]] == [eid]
    matrix = await content(ReportType.ACH_ANALYSIS, matrix_id=eid)
    for key in ("hypotheses", "evidence", "ratings"):
        assert [row["id"] for row in matrix[key]] == [eid]
    with pytest.raises(ReportInputError, match="Entity not found"):
        await content(ReportType.ENTITY_PROFILE, entity_id=foreign)
    with pytest.raises(ReportInputError, match="Matrix not found"):
        await content(ReportType.ACH_ANALYSIS, matrix_id=foreign)
