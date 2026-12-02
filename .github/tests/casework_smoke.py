"""Exercise the installed application as the owner on a disposable release database."""
import csv
import io
import os
import sys
import time

import httpx
from docx import Document
from openpyxl import load_workbook
from PIL import Image, ImageDraw, ImageFont
from reportlab.pdfgen import canvas

CASE = "Release casework"
NAMES = {"notes.txt", "receipt.pdf", "letter.docx", "scan.pdf", "photo.png", "mixed.pdf"}


def fixtures():
    lines = [
        "On April 15, 2024, Olivia Smith met Daniel Carter in London.",
        "The group reviewed marigold deliveries and counted six crates.",
    ]
    yield "notes.txt", "\n".join(lines).encode(), "text/plain"

    buf = io.BytesIO()
    pdf = canvas.Canvas(buf)
    for i, line in enumerate(lines):
        pdf.drawString(60, 770 - 35 * i, line)
    pdf.save()
    yield "receipt.pdf", buf.getvalue(), "application/pdf"

    doc = Document()
    for line in lines:
        doc.add_paragraph(line)
    buf = io.BytesIO()
    doc.save(buf)
    yield "letter.docx", buf.getvalue(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

    image = Image.new("RGB", (1450, 200), "white")
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    yield "blank.png", buf.getvalue(), "image/png"
    draw = ImageDraw.Draw(image)
    for i, line in enumerate(lines):
        draw.text((30, 18 + 72 * i), line, fill="black", font=ImageFont.load_default(size=40))
    for name, fmt, mime in [("scan.pdf", "PDF", "application/pdf"), ("photo.png", "PNG", "image/png")]:
        buf = io.BytesIO()
        image.save(buf, format=fmt, resolution=120)
        yield name, buf.getvalue(), mime

    buf = io.BytesIO()
    pdf = canvas.Canvas(buf)
    pdf.drawString(60, 770, "Delivery receipt number 104.")
    pdf.showPage()
    pdf.drawInlineImage(image, 24, 600, width=540, height=75)
    pdf.save()
    yield "mixed.pdf", buf.getvalue(), "application/pdf"


def request(client, method, path, **kwargs):
    for _ in range(3):
        response = client.request(method, path, **kwargs)
        if response.status_code != 429:
            break
        time.sleep(min(61, int(response.headers.get("Retry-After", "60")) + 1))
    response.raise_for_status()
    return response


def call(client, path, method="GET", **kwargs):
    return request(client, method, path, **kwargs).json()


def wait_job(client, job_id, name, *, expect_failure=False):
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        job = call(client, f"ingest/job/{job_id}")
        if job["status"] in {"failed", "dead", "completed"}:
            if name == "blank.png" or expect_failure:
                assert job["status"] == "failed" and job["error"], (name, job)
            else:
                assert job["status"] == "completed", (name, job)
            return
        time.sleep(2)
    raise TimeoutError(f"{name} stalled at {job['status']}")


def documents(client):
    return {row["filename"]: row["id"] for row in call(client, "documents/items")["items"]}


def create(client):
    files = {file[0]: file for file in fixtures()}

    def upload(name):
        return call(client, "ingest/upload", "POST", files={"file": files[name]})["job_id"]

    for name in ("blank.png", "notes.txt"):
        wait_job(client, upload(name), name)
    uploaded = documents(client)
    failed = call(client, f"documents/items/{uploaded['blank.png']}")
    assert failed["status"] == "failed" and failed["processing_error"], failed
    note = uploaded["notes.txt"]
    project = call(client, "projects/", "POST", json={"name": CASE})["id"]
    call(client, f"projects/{project}/documents", "POST", json={"document_id": note})
    call(client, "projects/active", "PUT", json={"project_id": project})
    jobs = {name: upload(name) for name in sorted(NAMES - {"notes.txt"})}
    for name, job_id in jobs.items():
        wait_job(client, job_id, name)
    assert upload("photo.png") == jobs["photo.png"]
    # Do this before ANY manual OCR or parse. A retry could conceal a broken
    # automatic extraction, parse subscription or timeline handoff.
    ids = documents(client)
    expected = {ids[name] for name in NAMES}
    hits = call(client, "search/", "POST", json={"mode": "keyword", "query": "marigold"})
    assert {row["doc_id"] for row in hits["items"]} == expected, hits
    for name in sorted(NAMES):
        events = call(client, f"timeline/document/{ids[name]}")["events"]
        assert len(events) == 1 and events[0]["date_start"].startswith("2024-04-15"), (name, events)
    print("Automatic search and timeline passed for all six documents before retries.")

    # Reprocessing must replace existing data without duplicating it.
    scan = documents(client)["scan.pdf"]
    manual = call(client, "ocr/document", "POST", json={"document_id": scan, "engine": "tesseract"})
    assert "marigold" in manual["text"]
    for _ in range(2):
        call(client, f"parse/document/{note}/sync", "POST")


def verify(client):
    active = call(client, "projects/active")
    assert active["active"] and active["project"]["name"] == CASE, active
    project = active["project_id"]
    ids = documents(client)
    png = next(file for file in fixtures() if file[0] == "photo.png")
    duplicate = call(client, "ingest/upload", "POST", files={"file": png})["job_id"]
    job = call(client, f"ingest/job/{duplicate}")
    assert job["status"] == "completed", job
    expected = {ids[name] for name in NAMES}
    members = call(client, f"projects/{project}/documents")
    assert {item["document_id"] for item in members} == expected, members
    stats = call(client, f"projects/{project}/stats")
    assert stats["document_count"] == len(expected), stats

    for name in sorted(NAMES):
        row = call(client, f"documents/{ids[name]}/content")
        assert row["content"].lower().count("marigold") == 1, (name, row)
        if name == "mixed.pdf":
            assert row["total_pages"] == 2 and "receipt number 104" in row["content"], row
    pattern = call(client, "search/regex", "POST", json={
        "pattern": "mari[g]old", "project_id": project,
    })
    assert not pattern.get("error") and {m["document_id"] for m in pattern["matches"]} == expected, pattern
    with_model = os.environ.get("ARKHAM_TEST_MINILM") == "1"
    for mode in ("keyword", "hybrid", "semantic") if with_model else ("keyword", "hybrid"):
        for pdf_only in (False, True):
            filters = {"file_types": ["pdf"]} if pdf_only else {}
            hits = call(client, "search/", "POST", json={
                "query": "marigold", "mode": mode, "filters": filters,
            })
            wanted = {ids[name] for name in NAMES if not pdf_only or name.endswith(".pdf")}
            actual = {row.get("document_id") or row.get("doc_id") for row in hits["items"]}
            assert actual == wanted, (mode, filters, hits)
            # Dense retrieval can include both pages of mixed.pdf.
            passages = {(row["doc_id"], row["chunk_id"]) for row in hits["items"]}
            assert len(passages) == len(hits["items"]) == hits["total"]
            if mode == "keyword" or not with_model:
                assert len(passages) == len(wanted)
            if mode == "hybrid":
                assert bool(hits.get("warning")) != with_model, hits
    entities = call(client, "entities/items")["items"]
    assert any("Olivia" in row["name"] for row in entities), entities
    events = call(client, f"timeline/document/{ids['notes.txt']}")["events"]
    assert len(events) == 1 and events[0]["date_start"].startswith("2024-04-15"), events
    call(client, "settings/export")
    sources = call(client, "summary/sources/projects")["items"]
    assert any(row["id"] == project and row["metadata"]["document_count"] == len(NAMES) for row in sources)
    result = call(client, "summary/", "POST", json={"source_type": "project", "source_ids": [project]})
    assert result["status"] == "completed", result
    assert call(client, f"summary/{result['summary_id']}")["content"]

    for fmt in ("csv", "json", "xlsx"):
        job = call(client, "export/jobs", "POST", json={"format": fmt, "target": "documents"})
        data = request(client, "GET", f"export/jobs/{job['id']}/download")
        if fmt == "json":
            rows = [row.values() for row in data.json()["data"]]
        elif fmt == "csv":
            rows = csv.reader(io.StringIO(data.content.decode("utf-8-sig")))
        else:
            rows = load_workbook(io.BytesIO(data.content), read_only=True).active.values
        found = {str(item) for row in rows for item in row}
        assert NAMES <= found, (fmt, NAMES - found)


def indexing_outage(client, phase):
    """Fail a real upload before restart and repair the saved document afterward."""
    project = call(client, "projects/active")["project_id"]
    call(client, "projects/active", "PUT", json={"project_id": None})
    name, marker = "index-retry.txt", "cloverfield"
    original = (f"Delivery route {marker} resumed this morning. "
                "The distribution center reopened after the repairs and sent two trucks to the next depot.")

    def upload():
        return call(client, "ingest/upload", "POST", files={
            "file": (name, original.encode(), "text/plain"),
        })["job_id"]

    try:
        if phase == "create":
            call(client, "shards/parse/unload", "POST")
            try:
                failed_job = upload()
                wait_job(client, failed_job, name, expect_failure=True)
            finally:
                call(client, "shards/load", "POST", json={"name": "parse"})

        matches = [d for d in call(client, "documents/items")["items"] if d["filename"] == name]
        assert len(matches) == 1, matches
        doc = matches[0]
        assert doc["status"] == "failed" and "index" in doc["processing_error"].lower(), doc
        doc_id = doc["id"]
        assert original in call(client, f"documents/{doc_id}/content")["content"]
        job_id = upload()
        job = call(client, f"ingest/job/{job_id}")
        assert job["status"] == "failed" and job["error"], job
        if phase == "create":
            assert job_id == failed_job
        else:
            before = call(client, "search/", "POST", json={"query": marker, "mode": "keyword"})
            assert before["total"] == 0 and before.get("warning"), before
            result = call(client, f"documents/items/{doc_id}/retry-index", "POST")
            assert result["chunks_saved"] == 1, result
            job = call(client, f"ingest/job/{job_id}")
            assert job["status"] == "completed" and not job["error"], job
            hits = call(client, "search/", "POST", json={"query": marker, "mode": "keyword"})
            assert hits["total"] == 1 and hits["items"][0]["doc_id"] == doc_id, hits
            assert upload() == job_id
            print("Index outage remained visible after restart. Retry repaired the original upload.")
    finally:
        call(client, "projects/active", "PUT", json={"project_id": project})


if __name__ == "__main__":
    phase = sys.argv[1]
    assert phase in {"create", "restart"}
    with httpx.Client(base_url="http://127.0.0.1:8100/api/", timeout=180, trust_env=False) as client:
        login = call(client, "auth/jwt/login", "POST", data={
            "username": "release-admin@example.org", "password": os.environ["ARKHAM_TEST_OWNER_PASSWORD"],
        })
        client.headers["Authorization"] = "Bearer " + login["access_token"]
        if phase == "create":
            create(client)
        verify(client)
        indexing_outage(client, phase)
        print(f"Casework {phase} passed for six documents, search, entities, timeline and exports.")
