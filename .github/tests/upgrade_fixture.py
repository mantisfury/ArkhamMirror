"""Run inside the previous or candidate app with its actual HTTP and storage services."""

import asyncio
import json
import os
import sys
import time

import httpx
import psycopg2

from arkham_frame.services.config import ConfigService
from arkham_frame.services.database import DatabaseService
from arkham_frame.services.documents import DocumentService
from arkham_frame.services.storage import StorageService

EMAIL = "upgrade-owner@example.org"
ORIGINAL = b"Synthetic case attachment retained through upgrade and restore.\n"
LETTER = {"title": "Prior release letter", "content": "Synthetic worksheet for upgrade verification.",
          "letter_type": "custom", "recipient_name": "Release testing"}


def request(client, method, path, code=200, **kwargs):
    response = client.request(method, path, **kwargs)
    assert response.status_code == code, f"{method} {path}: expected {code}, got {response.status_code}"
    return response


def sign_in(client):
    return request(client, "POST", "auth/jwt/login", data={
        "username": EMAIL, "password": os.environ["UPGRADE_LOGIN_PASSWORD"],
    }).json()["access_token"]


async def seed_file():
    config = ConfigService()
    database = DatabaseService(config)
    storage = StorageService(config)
    await database.initialize()
    await storage.initialize()
    document = await DocumentService(db=database, storage=storage).create_document(
        "original-case-attachment.txt", ORIGINAL
    )
    content, _ = await storage.retrieve(document.storage_id)
    assert content == ORIGINAL
    relative = (await storage.get_file_info(document.storage_id)).path
    await storage.shutdown()
    return {"document_id": document.id, "storage_id": document.storage_id, "relative": relative}


async def verify_files(state, phase):
    from uuid import UUID
    from arkham_frame.middleware.tenant import set_current_tenant_id

    config = ConfigService()
    database = DatabaseService(config)
    await database.initialize()
    storage = StorageService(config, db=database)
    await storage.initialize()
    set_current_tenant_id(UUID(state["tenant_id"]))
    try:
        # This older fixture has no document owner. Verify retention offline
        # without granting the signed-in organization access to its bytes.
        assert await storage.get_file_info(state["storage_id"]) is None
        original = (storage.base_path / state["relative"]).resolve()
        assert original.is_relative_to(storage.base_path)
        assert original.read_bytes() == ORIGINAL
        marker = await storage.store(
            f"upgrade-checks/{phase}.txt", b"Candidate can write and read.", category="temp"
        )
        assert (await storage.retrieve(marker))[0] == b"Candidate can write and read."
        assert await storage.delete(marker)
    finally:
        set_current_tenant_id(None)
        await database.shutdown()


def seed(client):
    request(client, "POST", "auth/setup", json={
        "tenant_name": "Prior installation", "tenant_slug": "prior", "admin_email": EMAIL,
        "admin_password": os.environ["UPGRADE_LOGIN_PASSWORD"],
    })
    token = sign_in(client)
    client.headers["Authorization"] = "Bearer " + token
    identity = request(client, "GET", "auth/me").json()
    letter = request(client, "POST", "letters/", 201, json=LETTER).json()
    print(json.dumps({"token": token, "tenant_id": identity["tenant_id"], "user_id": identity["id"],
                      "letter_id": letter["id"]}))


def verify(client, phase):
    state = json.loads(os.environ["UPGRADE_STATE"])
    assert os.getuid() == 10001
    assert request(client, "GET", "auth/setup-required").json() == {"setup_required": False}
    client.headers["Authorization"] = "Bearer " + state["token"]
    # Old tokens have no server-side sign-in. Upgrade and restore must both
    # reject them while retaining the original account and password.
    request(client, "GET", "auth/me", 401)
    client.headers.pop("Authorization")
    client.headers["Authorization"] = "Bearer " + sign_in(client)
    me = request(client, "GET", "auth/me").json()
    assert me["id"] == state["user_id"] and me["tenant_id"] == state["tenant_id"] and me["is_superuser"]
    old_letter = request(client, "GET", "letters/" + state["letter_id"]).json()
    assert old_letter["title"] == LETTER["title"] and old_letter["content"] == LETTER["content"]
    # A canonical document created by the previous release has no owner.
    # Preserve its database row and file without silently granting access.
    request(client, "GET", "documents/items/" + state["document_id"], 404)
    with psycopg2.connect(os.environ["DATABASE_URL"]) as db, db.cursor() as cur:
        cur.execute("SELECT '[1,0]'::vector <-> '[1,0]'::vector")
        assert cur.fetchone() == (0.0,)
        cur.execute("SELECT tenant_id, storage_id FROM arkham_frame.documents WHERE id=%s", (state["document_id"],))
        assert cur.fetchone() == (None, state["storage_id"])
        cur.execute("SELECT COUNT(*) FROM public.arkham_letters WHERE title=%s", ("Candidate upgrade",))
        assert cur.fetchone() == (0,)
        # Retained indexes depend on the database's original text ordering.
        cur.execute("""
            SELECT datcollversion IS NOT DISTINCT FROM pg_database_collation_actual_version(oid)
            FROM pg_database WHERE datname = current_database()
        """)
        assert cur.fetchone() == (True,), "Database collation changed during upgrade"
        # PostgreSQL's own PGP support must work without the gpg executable.
        cur.execute("CREATE EXTENSION IF NOT EXISTS pgcrypto")
        cur.execute("SELECT pgp_sym_decrypt(pgp_sym_encrypt('fixture', 'test'), 'test')")
        assert cur.fetchone() == ("fixture",)
        db.rollback()  # Do not leave a new extension installed by the check.
    created = request(client, "POST", "letters/", 201, json={**LETTER, "title": "Candidate " + phase}).json()
    assert request(client, "GET", "letters/" + created["id"]).json()["title"] == "Candidate " + phase
    asyncio.run(verify_files(state, phase))
    print(f"Passed {phase} with fresh sign-in, prior sign-in rejected, case recovery and writable storage.")


def verify_case_workflow(client):
    client.headers["Authorization"] = "Bearer " + sign_in(client)
    filename = "release-case-notes.txt"
    contents = b"A synthetic interview conducted by the release team.\n" * 12
    job = request(client, "POST", "ingest/upload", files={"file": (filename, contents, "text/plain")}).json()
    assert job["filename"] == filename
    deadline = time.monotonic() + 150
    while time.monotonic() < deadline:
        status = request(client, "GET", "ingest/job/" + job["job_id"]).json()
        assert status["status"] not in {"failed", "dead"}, f"Ingest job failed: {status['error']}"
        items = request(client, "GET", "documents/items", params={"q": filename}).json()["items"]
        matches = [item for item in items if item["filename"] == filename]
        if status["status"] == "completed" and matches:
            break
        time.sleep(2)
    else:
        raise AssertionError(f"Ingest did not produce a document; last state {status['status']}")
    document_id = matches[0]["id"]
    document = request(client, "GET", "documents/items/" + document_id).json()
    assert document["filename"] == filename and document["file_size"] == len(contents)
    extracted = request(client, "GET", f"documents/{document_id}/content").json()
    assert contents.decode().strip() in extracted["content"]
    export = request(client, "POST", "export/jobs", 201, json={"format": "json", "target": "documents"}).json()
    status = client.get("export/jobs/" + export["id"])
    assert status.status_code == 200, (
        f"Looking up the new export returned HTTP {status.status_code}; "
        f"creation reported status {export['status']}, error {export['error']}"
    )
    complete = status.json()
    assert complete["status"] == "completed", f"Export failed: {complete['error']}"
    result = request(client, "GET", f"export/jobs/{export['id']}/download").json()
    assert any(item["id"] == document_id and item["filename"] == filename for item in result["data"])
    if "UPGRADE_STATE" in os.environ:
        old_document = json.loads(os.environ["UPGRADE_STATE"])["document_id"]
        assert all(item["id"] != old_document for item in result["data"])
    print("Passed owner upload, background ingest, document retrieval and JSON export download.")


with httpx.Client(base_url="http://127.0.0.1:8100/api/", timeout=45) as api:
    mode = sys.argv[1]
    if mode == "seed":
        seed(api)
    elif mode == "seed-file":
        state = json.loads(os.environ["UPGRADE_STATE"])
        state.update(asyncio.run(seed_file()))
        print(json.dumps(state))
    elif mode in {"upgrade", "restore"}:
        verify(api, mode)
        if mode == "restore":
            verify_case_workflow(api)
    elif mode == "workflow":
        verify_case_workflow(api)
    else:
        raise ValueError("Unknown upgrade fixture phase")
