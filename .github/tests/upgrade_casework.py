"""Synthetic 2.2.0 case data and checks against the installed application."""
import asyncio
import hashlib
import io
import json
import os
import sys
import time
from uuid import UUID, uuid4

import httpx
from reportlab.pdfgen import canvas

from casework_smoke import call, fixtures, indexing_outage, wait_job

EMAIL = "case-upgrade@example.org"
CASE = "April deliveries"
ORIGINALS = ("notes.txt", "scan.pdf")


def seed(api):
    case = call(api, "projects/", "POST", json={"name": CASE})
    original_hashes = {}
    for name, raw, mime in fixtures():
        if name in ORIGINALS:
            original_hashes[name] = hashlib.sha256(raw).hexdigest()
            job = call(api, "ingest/upload", "POST", files={"file": (name, raw, mime)})
            wait_job(api, job["job_id"], name)

    # The scan must fall beyond the first page of the OCR picker, even
    # after the query excludes text files. Upload distinct PDF notes.
    files = []
    for i in range(21):
        out = io.BytesIO()
        pdf = canvas.Canvas(out)
        pdf.drawString(60, 770, f"Later field note number {i}")
        pdf.save()
        files.append(("files", (f"newer-{i:02d}.pdf", out.getvalue(), "application/pdf")))
    batch = call(api, "ingest/upload/batch", "POST", files=files)
    assert batch["total_files"] == len(files) and not batch["failed"]
    for _ in range(90):
        status = call(api, f"ingest/batch/{batch['batch_id']}")
        assert not status["failed"], status
        if status["completed"] == len(files):
            break
        time.sleep(2)
    else:
        raise TimeoutError("Legacy PDF uploads did not complete")

    rows = call(api, "documents/items?page_size=100")["items"]
    by_name = {row["filename"]: row for row in rows}
    assert len(rows) == len(files) + 2
    scan = by_name["scan.pdf"]
    assert not scan["page_count"]
    assert api.get(f"documents/{scan['id']}/content").status_code == 404
    return {
        "project": case["id"],
        "ids": {row["filename"]: row["id"] for row in rows},
        "original_sha256": original_hashes,
    }


async def verify_originals(state):
    # Load the candidate's storage implementation only after restart.
    from arkham_frame.middleware.tenant import get_current_tenant_id, set_current_tenant_id
    from arkham_frame.services.config import ConfigService
    from arkham_frame.services.database import DatabaseService
    from arkham_frame.services.storage import FileNotFoundError as StorageFileNotFound, StorageService

    config = ConfigService()
    database = DatabaseService(config)
    storage = StorageService(config, db=database)
    owner_org = UUID(state["tenant"])
    other_org = uuid4()
    previous = get_current_tenant_id()
    try:
        await database.initialize()
        await storage.initialize()
        for name in ORIGINALS:
            set_current_tenant_id(owner_org)
            row = await database.fetch_one(
                "SELECT storage_id FROM arkham_frame.documents WHERE id = ? AND tenant_id = ?",
                [state["ids"][name], str(owner_org)],
            )
            assert row and row["storage_id"], f"Missing original for {name}"
            content, _ = await storage.retrieve(row["storage_id"])
            assert hashlib.sha256(content).hexdigest() == state["original_sha256"][name], name
            set_current_tenant_id(other_org)
            try:
                await storage.retrieve(row["storage_id"])
            except StorageFileNotFound:
                pass
            else:
                raise AssertionError(f"Another organization could read {name}")
    finally:
        set_current_tenant_id(previous)
        # Storage shutdown would write this snapshot over the live server's metadata.
        await database.shutdown()


def search(api):
    hits = call(api, "search/", "POST", json={"mode": "keyword", "query": "marigold"})
    return {item.get("document_id") or item.get("doc_id") for item in hits["items"]}


def run(api, phase):
    password = os.environ["ARKHAM_TEST_OWNER_PASSWORD"]
    assert call(api, "auth/setup-required")["setup_required"] == (phase == "seed")
    if phase == "seed":
        call(api, "auth/setup", "POST", json={
            "setup_token": os.environ["ARKHAM_TEST_SETUP_TOKEN"],
            "tenant_name": "Case Upgrade", "tenant_slug": "case-upgrade",
            "admin_email": EMAIL, "admin_password": password,
        })
    auth = call(api, "auth/jwt/login", "POST", data={"username": EMAIL, "password": password})
    api.headers["Authorization"] = "Bearer " + auth["access_token"]
    me = call(api, "auth/me")
    state = seed(api) if phase == "seed" else json.loads(os.environ["UPGRADE_STATE"])
    project = state["project"]
    note, scan = (state["ids"][name] for name in ORIGINALS)
    text = call(api, f"documents/{note}/content")["content"]
    assert "marigold" in text
    identity = {
        "tenant": me["tenant_id"], "owner": me["id"],
        "note_sha256": hashlib.sha256(text.encode()).hexdigest(),
    }
    if phase == "seed":
        print(json.dumps({**state, **identity}))
        return

    assert all(state[key] == value for key, value in identity.items())
    if phase == "held":
        assert api.get(f"projects/{project}").status_code == 404
        assert call(api, "projects/")["total"] == 0
        assert search(api) == {note}
        rows = call(api, "documents/items?page_size=100")["items"]
        assert {row["filename"]: row["id"] for row in rows} == state["ids"]
        picker = call(api, "documents/items?ocr_only=true")
        assert picker["total"] == 22 and len(picker["items"]) == 20
        missing_mime = call(api, "documents/items?ocr_only=true&q=newer-01.pdf")
        assert missing_mime["total"] == 1
        assert missing_mime["items"][0]["id"] == state["ids"]["newer-01.pdf"]
    elif phase == "recovered":
        assert call(api, f"projects/{project}")["name"] == CASE
        assert not call(api, "projects/active")["active"]
        for doc in (note, scan):
            call(api, f"projects/{project}/documents", "POST", json={"document_id": doc})
        indexing_outage(api, "create")
    elif phase == "restart":
        asyncio.run(verify_originals(state))
        # The browser's selection is tab-local. The API default stayed Global.
        assert not call(api, "projects/active")["active"]
        api.headers["X-Arkham-Project"] = project
        assert call(api, "projects/active")["project_id"] == project
        assert call(api, f"projects/{project}/stats")["document_count"] == 2
        assert call(api, f"documents/{scan}/content")["content"].lower().count("marigold") == 1
        assert search(api) == {scan, note}
        del api.headers["X-Arkham-Project"]
        rows = call(api, "documents/items?q=index-retry.txt")["items"]
        assert len(rows) == 1 and not rows[0]["processing_error"]
        hits = call(api, "search/", "POST", json={"query": "cloverfield", "mode": "keyword"})
        assert hits["total"] == 1 and hits["items"][0]["doc_id"] == rows[0]["id"]
    else:
        raise ValueError("Unrecognized upgrade phase")
    print(f"Case upgrade phase {phase} passed.")


if __name__ == "__main__":
    with httpx.Client(base_url="http://127.0.0.1:8100/api/", timeout=180, trust_env=False) as client:
        run(client, sys.argv[1])
