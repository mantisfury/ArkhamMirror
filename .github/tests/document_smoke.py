"""Run inside the application container of a disposable release-test Compose stack."""

import asyncio
import json
import os
import secrets
import uuid
import zipfile
from pathlib import Path

import httpx
import psycopg2
from fastapi_users.password import PasswordHelper


def check_install():
    db_url = os.environ["ARKHAM_TEST_DATABASE_URL"]
    password = secrets.token_urlsafe(32)
    password_hash = PasswordHelper().hash(password)
    orgs = [str(uuid.uuid4()) for _ in range(2)]
    entities = [str(uuid.uuid4()) for _ in orgs]
    emails = {}
    with psycopg2.connect(db_url) as db, db.cursor() as cur:
        for i, org in enumerate(orgs):
            cur.execute("""INSERT INTO arkham_auth.tenants
                (id, name, slug, is_active, max_users, max_documents, created_at, updated_at)
                VALUES (%s,%s,%s,true,10,100,now(),now())""", (org, "CI group", org))
            for role in ("analyst", "viewer"):
                email = f"{role}-{org}@example.org"
                cur.execute("""INSERT INTO arkham_auth.users
                    (id, email, hashed_password, is_active, is_verified, is_superuser, role, tenant_id, created_at)
                    VALUES (%s,%s,%s,true,true,false,%s,%s,now())""",
                    (str(uuid.uuid4()), email, password_hash, role, org))
                emails[i, role] = email
            cur.execute("""INSERT INTO public.arkham_entities (id, name, entity_type, tenant_id)
                           VALUES (%s,%s,'person',%s)""", (entities[i], f"Case {org}", org))
            cur.execute("""INSERT INTO public.arkham_timeline_events
                (id, document_id, text, date_start, precision, confidence, event_type, tenant_id)
                VALUES (%s,%s,%s,now(),'day',1,'event',%s)""", (org, entities[i], f"Date {org}", org))
            cur.execute("""INSERT INTO arkham_contradictions.contradictions
                (id, doc_a_id, doc_b_id, claim_a, claim_b, contradiction_type, severity, tenant_id)
                VALUES (%s,%s,%s,%s,'Second account','factual','low',%s)""",
                (org, org, entities[i], f"Statement {org}", org))
            cur.execute("""INSERT INTO arkham_ach.matrices (id, title, tenant_id)
                           VALUES (%s,%s,%s)""", (org, f"Matrix {org}", org))

    with httpx.Client(base_url="http://127.0.0.1:8100/api/", timeout=45) as client:
        def api(method, path, user=None, status=200, **kwargs):
            headers = {"Authorization": f"Bearer {user}"} if user else {}
            response = client.request(method, path, headers=headers, **kwargs)
            assert response.status_code == status, (method, path, response.status_code, response.text[:250])
            return response

        tokens = {k: api("POST", "auth/jwt/login", data={"username": email, "password": password})
                  .json()["access_token"] for k, email in emails.items()}
        user, reader, outsider = tokens[0, "analyst"], tokens[0, "viewer"], tokens[1, "analyst"]
        for shard in ("letters", "reports", "packets"):
            api("GET", f"{shard}/", status=401)
            assert api("GET", f"{shard}/", outsider).json()["total"] == 0

        letter_body = {"title": "Release correspondence", "content": "Literal <b>case</b> & detail",
                       "letter_type": "custom", "recipient_name": "Research & Review"}
        api("POST", "letters/", reader, 403, json=letter_body)
        letter = api("POST", "letters/", user, 201, json=letter_body).json()
        letter_path = f"letters/{letter['id']}"
        api("POST", letter_path + "/export", user, json={"export_format": "html"})
        export = api("GET", letter_path + "/download", reader)
        assert "attachment" in export.headers["Content-Disposition"]
        assert "&lt;b&gt;case&lt;/b&gt;" in export.text
        report_body = {"title": "Case profile", "report_type": "entity_profile",
                       "output_format": "json", "parameters": {"entity_id": entities[0]}}
        api("POST", "reports/", reader, 403, json=report_body)
        report = api("POST", "reports/", user, 201, json=report_body).json()
        assert report["status"] == "completed", report["error"]
        report_path = f"reports/{report['id']}"
        own = api("GET", report_path + "/download", reader)
        assert f"Case {orgs[0]}" in own.text and orgs[1] not in own.text
        for kind, marker in (("timeline", "Date"), ("contradiction", "Statement"), ("ach_analysis", "Matrix")):
            options = {"matrix_id": orgs[0]} if kind == "ach_analysis" else {}
            result = api("POST", "reports/", user, 201, json={**report_body, "report_type": kind, "parameters": options}).json()
            assert result["status"] == "completed", result["error"]
            artifact = api("GET", f"reports/{result['id']}/download", reader)
            assert f"{marker} {orgs[0]}" in artifact.text and orgs[1] not in artifact.text
        result = api("POST", "reports/", user, 201, json={**report_body, "report_type": "summary", "parameters": {}}).json()
        summary = api("GET", f"reports/{result['id']}/download", reader).json()["content"]
        for category in ("entities", "timeline_events", "contradictions"):
            assert summary[category]["total"] == 1
        foreign = api("POST", "reports/", outsider, 201, json=report_body).json()
        assert foreign["status"] == "failed" and orgs[0] not in json.dumps(foreign)
        for path in (letter_path, report_path):
            api("GET", path, reader)
            api("GET", path, outsider, 404)
            api("GET", path + "/download", outsider, 404)
            api("GET", path + "/download", status=401)
            api("DELETE", path, outsider, 404)

        def create_packet(token):
            return "packets/" + api("POST", "packets/", token, 201, json={"name": "Case bundle"}).json()["id"]

        packet, other_packet = create_packet(user), create_packet(outsider)
        ref = {"content_type": "report", "content_id": report["id"], "content_title": "Old label"}
        api("POST", other_packet + "/contents", outsider, 400, json=ref)
        added = api("POST", packet + "/contents", user, 201, json=ref).json()
        assert added["content_title"] == report["title"]
        reference = {"content_type": "entity", "content_id": entities[1], "content_title": "Saved reference"}
        api("POST", packet + "/contents", user, 201, json=reference)
        api("GET", packet + "/contents", outsider, 404)
        api("POST", packet + "/export", reader, 403, json={"format": "zip"})
        for fmt in ("zip", "json"):
            response = api("POST", packet + "/export", user, json={"format": fmt}).json()
            assert response["contents_exported"] == 2 and not response["errors"], response
            bundle = Path(response["file_path"])
            if fmt == "zip":
                with zipfile.ZipFile(bundle) as z:
                    manifest = json.loads(z.read("manifest.json"))
                    attachments = {item["content_type"]: json.loads(z.read(item["filename"])) for item in manifest["contents"]}
            else:
                attachments = {item["content_type"]: item["data"] for item in json.loads(bundle.read_bytes())["contents"]}
            assert attachments["entity"] == {"reference_only": True, "content_type": "entity", "content_id": entities[1]}
            attachment = attachments["report"]
            assert attachment["id"] == report["id"] and attachment["title"] == report["title"]
            assert set(attachment) == {"id", "title", "report_type", "status", "output_format"}
            api("POST", "packets/import", outsider, 400, json={"file_path": str(bundle)})
            imported = api("POST", "packets/import", user, 201, json={"file_path": str(bundle)}).json()
            assert imported["contents_imported"] == 2 and not imported["errors"]
        # Global legacy surfaces have no tenant ownership contract, even for an
        # authorized analyst. Tenant document and packet successes are checked above.
        for path in ("events/", "dashboard/jobs", "projects/", "ach/matrices"):
            api("GET", path, status=401)
            api("GET", path, user, 403)
            api("GET", path, outsider, 403)

    from arkham_frame.middleware.rate_limit import check_rate_limit

    async def check_shared_counter(key):
        counts = await asyncio.gather(*(check_rate_limit(key, limit=2, window_seconds=3600) for _ in range(3)))
        assert sorted((count, accepted) for accepted, count, _ in counts) == [(1, True), (2, True), (3, False)]

    counter_key = "ci-counter:" + str(uuid.uuid4())
    try:
        asyncio.run(check_shared_counter(counter_key))
    finally:
        with psycopg2.connect(db_url) as db, db.cursor() as cur:
            cur.execute("DELETE FROM arkham_frame.rate_limits WHERE key = %s", (counter_key,))
    print("Passed two-organization login, report source isolation, letter export, packet bundles, event privacy and concurrent PostgreSQL rate limiting.")


if __name__ == "__main__":
    check_install()
