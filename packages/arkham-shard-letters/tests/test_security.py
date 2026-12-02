"""Security regression tests for ordinary Letters routes, persisted data and exports."""
import asyncio
import os
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from docx import Document
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from arkham_frame.auth.dependencies import get_async_session, get_jwt_strategy, get_user_manager
from arkham_frame.auth.manager import UserManager
from arkham_frame.middleware.tenant import TenantContextMiddleware, set_current_tenant_id
from arkham_frame.services.database import DatabaseService
from arkham_shard_letters.api import router
from arkham_shard_letters.models import ExportFormat, Letter, LetterType
from arkham_shard_letters.shard import LettersShard

BASE = "/api/letters"


@pytest.fixture
def api():
    tenant = SimpleNamespace(id=uuid4(), is_active=True)
    user = SimpleNamespace(id=uuid4(), tenant_id=tenant.id, role="analyst", is_active=True, session_revision=0)
    user_db = AsyncMock()
    user_db.get.return_value = user
    session = AsyncMock()
    session.scalar.return_value = 1  # live sign-in
    session.get.return_value = tenant
    app = FastAPI()
    app.add_middleware(TenantContextMiddleware)
    app.dependency_overrides[get_user_manager] = lambda: UserManager(user_db)
    app.dependency_overrides[get_async_session] = lambda: session
    app.include_router(router)
    token = asyncio.run(get_jwt_strategy(session).write_token(user))
    with TestClient(app) as client:
        yield app, client, user, tenant, {"Authorization": f"Bearer {token}"}


def test_every_route_requires_authenticated_active_tenant_and_every_write_requires_analyst(api):
    app, client, user, tenant, headers = api
    for route in router.routes:
        path = route.path.replace("{template_id}", "template").replace("{letter_id}", "letter")
        for method in route.methods:
            assert client.request(method, path, json={}).status_code == 401, (method, path)
            tenant.is_active = False
            assert client.request(method, path, headers=headers, json={}).status_code == 403, (method, path)
            tenant.is_active = True
            if method != "GET":
                user.role = "viewer"
                assert client.request(method, path, headers=headers, json={}).status_code == 403, (method, path)
                user.role = "analyst"
    user.is_active = False
    assert client.get(BASE + "/count", headers=headers).status_code == 401
    user.is_active = True
    user.tenant_id = None
    assert client.get(BASE + "/count", headers=headers).status_code == 403


@pytest.fixture
def database():
    url = os.getenv("ARKHAM_TEST_DATABASE_URL")
    if not url:
        pytest.skip("ARKHAM_TEST_DATABASE_URL required for the PostgreSQL upgrade regression")
    schema = "letter_test_" + uuid4().hex
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(text(f"CREATE SCHEMA {schema}"))
    test_url = make_url(url).update_query_dict({"options": f"-csearch_path={schema}"})
    db = DatabaseService(SimpleNamespace(database_url=test_url.render_as_string(hide_password=False)))
    try:
        asyncio.run(db.initialize())
        yield db
    finally:
        asyncio.run(db.shutdown())
        with engine.begin() as connection:
            connection.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        engine.dispose()


def test_postgres_ownership_exports_and_upgrade(api, database, tmp_path, monkeypatch):
    app, client, user, tenant, headers = api
    client.headers.update(headers)
    shard = LettersShard()
    frame = SimpleNamespace(database=database, events=None, app=app)
    asyncio.run(shard.initialize(frame))

    # Represent the prior schema and retained file metadata before another startup.
    asyncio.run(database.execute("ALTER TABLE arkham_letters DROP COLUMN last_export_content"))
    legacy_file = tmp_path / "legacy-letter.txt"
    legacy_file.write_text("Original file on disk")
    legacy_id = str(uuid4())
    legacy_template = str(uuid4())
    asyncio.run(database.execute(
        """INSERT INTO arkham_letters (id, title, letter_type, last_export_path, last_export_format)
           VALUES (?, 'Unassigned letter', 'custom', ?, 'txt')""",
        [legacy_id, str(legacy_file)],
    ))
    asyncio.run(database.execute(
        """INSERT INTO arkham_letter_templates (id, name, letter_type, content_template)
           VALUES (?, 'Unassigned template', 'custom', 'Private')""",
        [legacy_template],
    ))
    old_derived = []
    # Owned copies may contain someone else's previously rendered template.
    for native_id, metadata in [(legacy_template, '{}'), (None, '{"from_shared_template":true}'),
                                (None, '{"shared_template_id":"previous-source"}')]:
        derived_id = str(uuid4())
        old_derived.append(derived_id)
        asyncio.run(database.execute(
            """INSERT INTO arkham_letters (id, title, letter_type, tenant_id, template_id, metadata)
               VALUES (?, 'Old derived letter', 'custom', ?, ?, ?)""",
            [derived_id, str(tenant.id), native_id, metadata],
        ))
    asyncio.run(shard.initialize(frame))

    assert client.get(BASE + "/" + legacy_id).status_code == 404
    assert client.get(BASE + "/templates/" + legacy_template).status_code == 404
    assert client.get(BASE + "/count").json()["count"] == 0
    assert client.get(BASE + "/stats").json()["total_templates"] == 0
    assert client.delete(BASE + "/" + legacy_id).status_code == 404
    assert client.delete(BASE + "/templates/" + legacy_template).status_code == 404
    assert client.get(BASE + "/").json()["items"] == []
    assert client.get(BASE + "/templates").json() == []

    # Restarting the shard must not release historical copies pending review.
    asyncio.run(shard.initialize(frame))
    for derived in old_derived:
        target = BASE + "/" + derived
        assert client.get(target).status_code == 404
        assert client.put(target, json={"content": "Other"}).status_code == 404
        assert client.post(target + "/export", json={"export_format": "html"}).status_code == 404
        assert client.get(target + "/download").status_code == 404
        assert client.delete(target).status_code == 404
    assert client.get(BASE + "/stats").json()["total_letters"] == 0
    reviewed = old_derived[0]
    asyncio.run(database.execute("UPDATE arkham_letters SET content_reviewed=TRUE WHERE id=?", [reviewed]))
    assert client.get(BASE + "/" + reviewed).json()["title"] == "Old derived letter"
    assert client.delete(BASE + "/" + reviewed).status_code == 204

    template = {"name": "Notice", "letter_type": "custom", "description": "Fixture",
                "content_template": "Dear {{reader}},\n<em>Review & reply</em>"}
    response = client.post(BASE + "/templates", json=template)
    assert response.status_code == 201, response.text
    template_id = response.json()["id"]
    template_path = BASE + "/templates/" + template_id
    apply = {"title": "Notice", "template_id": template_id,
             "placeholder_values": [{"key": "reader", "value": "Ada"}]}
    response = client.post(BASE + "/apply-template", json=apply)
    assert response.status_code == 201, response.text
    letter_id = response.json()["id"]
    path = BASE + "/" + letter_id
    assert client.get(BASE + "/drafts").json()["items"][0]["id"] == letter_id
    for export_format in ExportFormat:
        response = client.post(path + "/export", json={"export_format": export_format.value})
        assert response.status_code == 200, response.text
        assert response.json()["file_path"] == path + "/download"
        user.role = "viewer"
        assert client.get(path).json()["last_export_path"] == path + "/download"
        download = client.get(path + "/download")
        assert download.status_code == 200
        assert download.headers["content-disposition"].startswith('attachment; filename="letter.')
        assert download.headers["cache-control"] == "private, no-store"
        assert download.headers["x-content-type-options"] == "nosniff"
        if export_format == ExportFormat.HTML:
            assert "&lt;em&gt;Review &amp; reply&lt;/em&gt;" in download.text
        elif export_format == ExportFormat.PDF:
            assert download.content.startswith(b"%PDF-")
        elif export_format == ExportFormat.DOCX:
            paragraphs = Document(BytesIO(download.content)).paragraphs
            assert any("<em>Review & reply</em>" in paragraph.text for paragraph in paragraphs)
        elif export_format == ExportFormat.MARKDOWN:
            assert "<em>" not in download.text
            assert "Dear Ada" in download.text
        else:
            assert "Dear Ada,\n<em>Review & reply</em>" in download.text
        user.role = "analyst"
    snapshot = client.get(path + "/download").content
    assert client.put(path, json={"content": "New draft"}).status_code == 200
    assert client.get(path + "/download").content == snapshot
    original = tenant.id
    user.tenant_id = tenant.id = uuid4()
    client.headers["X-Tenant-ID"] = str(original)
    assert client.get(BASE + "/stats").json()["total_letters"] == 0
    assert client.get(BASE + "/templates").json() == []
    assert client.get(BASE + "/drafts").json()["total"] == 0
    for method, target, data in [
        ("GET", path, {}), ("PUT", path, {"content": "Other"}), ("DELETE", path, {}),
        ("GET", template_path, {}), ("PUT", template_path, {"name": "Other"}), ("DELETE", template_path, {}),
        ("POST", BASE + "/apply-template", apply),
        ("POST", BASE + "/", {"title": "Other", "letter_type": "custom", "template_id": template_id}),
        ("POST", path + "/export", {"export_format": "txt"}), ("GET", path + "/download", {}),
    ]:
        assert client.request(method, target, json=data).status_code == 404, (method, target)
    user.tenant_id = tenant.id = original
    user.role = "admin"
    assert client.put(template_path, json={"name": "Updated"}).json()["name"] == "Updated"
    assert client.get(path).json()["content"] == "New draft"
    assert client.delete(template_path).status_code == 204
    assert client.delete(path).status_code == 204
    assert client.get(path + "/download").status_code == 404

    # An owner can recover the original letter without republishing the old export.
    asyncio.run(database.execute("UPDATE arkham_letters SET tenant_id=? WHERE id=?", [str(original), legacy_id]))
    legacy_path = BASE + "/" + legacy_id
    assert client.get(legacy_path).json()["last_export_path"] is None
    assert client.get(legacy_path + "/download").status_code == 404
    assert client.post(legacy_path + "/export", json={"export_format": "txt"}).status_code == 200
    assert b"Original file on disk" not in client.get(legacy_path + "/download").content
    assert client.delete(legacy_path).status_code == 204
    assert legacy_file.read_text() == "Original file on disk"

    # A delete that commits between generation and publication wins cleanly.
    disposable = client.post(BASE + "/", json={"title": "Temporary", "letter_type": "custom"}).json()["id"]
    async def remove_during_generation(letter, export_format):
        assert await shard.delete_letter(letter.id)
        return b"generated"

    monkeypatch.setattr(shard, "_generate_export", remove_during_generation)
    target = BASE + "/" + disposable
    assert client.post(target + "/export", json={"export_format": "txt"}).status_code == 404
    assert client.get(target + "/download").status_code == 404

    set_current_tenant_id(None)
    for call in (shard.get_letter(legacy_id), shard.list_templates(), shard.get_statistics(),
                 shard.get_export(legacy_id), shard.create_letter("Unknown", LetterType.CUSTOM)):
        with pytest.raises(RuntimeError, match="tenant context"):
            asyncio.run(call)


def test_letter_text_cannot_become_html_or_pdf_paragraph_markup(monkeypatch):
    # Inspect the actual Paragraph constructor inputs, using ordinary formatting tags.
    from reportlab.platypus import Paragraph
    observed = []
    def record(text, *args, **kwargs):
        observed.append(text)
        return Paragraph(text, *args, **kwargs)
    monkeypatch.setattr("reportlab.platypus.Paragraph", record)
    shard = LettersShard()
    sample = "<em>A & B</em>"
    letter = Letter(id="letter", title=sample, letter_type=LetterType.CUSTOM, content=sample,
                    sender_name=sample, sender_address=sample, sender_email=sample,
                    recipient_name=sample, recipient_address=sample, subject=sample,
                    reference_number=sample, re_line=sample)
    html = asyncio.run(shard._generate_export(letter, ExportFormat.HTML)).decode()
    assert sample not in html
    assert html.count("&lt;em&gt;A &amp; B&lt;/em&gt;") >= 10
    pdf = asyncio.run(shard._generate_export(letter, ExportFormat.PDF))
    assert pdf.startswith(b"%PDF-")
    assert all("<em>" not in paragraph for paragraph in observed)
    assert sum("&lt;em&gt;A &amp; B&lt;/em&gt;" in paragraph for paragraph in observed) >= 10


def test_template_substitution_is_literal_and_bounded():
    shard = LettersShard()
    assert shard._render_template("{{first}}", {"first": "{{second}}", "second": "value"}) == "{{second}}"
    with pytest.raises(ValueError, match="100,000"):
        shard._render_template("{{value}}" * 101, {"value": "x" * 10_000})



def test_letter_size_limits_preserve_editable_legacy_rows(api, database):
    app, client, _, _, headers = api
    client.headers.update(headers)
    shard = LettersShard()
    asyncio.run(shard.initialize(SimpleNamespace(database=database, events=None, app=app)))
    new = {"title": "T", "letter_type": "custom", "content": "x" * 99_998, "subject": "S"}
    assert client.post(BASE + "/", json={**new, "recipient_address": "x"}).status_code == 422
    assert client.get(BASE + "/count").json()["count"] == 0
    created = client.post(BASE + "/", json=new)
    assert created.status_code == 201
    letter_id = created.json()["id"]
    path = BASE + "/" + letter_id
    assert client.put(path, json={"title": "TT"}).status_code == 422
    assert client.get(path).json()["title"] == "T"

    # Older records remain readable. The same budget applies before invoking any renderer.
    asyncio.run(database.execute("UPDATE arkham_letters SET content=? WHERE id=?", ["y" * 120_000, letter_id]))
    assert len(client.get(path).json()["content"]) == 120_000
    for fmt in ExportFormat:
        result = client.post(path + "/export", json={"export_format": fmt.value})
        assert result.status_code == 422 and "100,000" in result.json()["detail"]
    assert client.get(path + "/download").status_code == 404
    assert client.put(path, json={"content": "y" * 110_000}).status_code == 200
    assert client.put(path, json={"content": "y" * 111_000}).status_code == 422

    many_lines = "a\n" * 2001
    assert client.put(path, json={"content": many_lines}).status_code == 200
    for fmt in ("pdf", "docx"):
        result = client.post(path + "/export", json={"export_format": fmt})
        assert result.status_code == 422 and "2,000" in result.json()["detail"]
    assert client.post(path + "/export", json={"export_format": "txt"}).status_code == 200
    assert client.put(path, json={"content": "ordinary letter"}).status_code == 200
    assert client.post(path + "/export", json={"export_format": "pdf"}).status_code == 200
    assert client.get(path + "/download").content.startswith(b"%PDF-")

    template = {"name": "Sample", "letter_type": "custom", "description": "",
                "content_template": "x" * 100_000, "subject_template": "S"}
    assert client.post(BASE + "/templates", json=template).status_code == 422
    template["content_template"] = "Sample {{person}}"
    created = client.post(BASE + "/templates", json=template)
    template_id = created.json()["id"]
    apply = {"title": "T", "template_id": template_id,
             "placeholder_values": [{"key": "person", "value": "x" * 100_000}]}
    assert client.post(BASE + "/apply-template", json=apply).status_code == 422
    update = {"content_template": "x" * 100_000}
    assert client.put(BASE + "/templates/" + template_id, json=update).status_code == 422


def test_pdf_preserves_long_uninterrupted_text_in_bounded_paragraphs(monkeypatch):
    from reportlab.platypus import Paragraph
    chunks = []
    def capture(value, *args, **kwargs):
        if value and set(value) == {"Q"}:
            chunks.append(value)
        return Paragraph(value, *args, **kwargs)
    monkeypatch.setattr("reportlab.platypus.Paragraph", capture)
    body = "Q" * 60_000
    letter = Letter(id="letter", title="Appendix", content=body, letter_type=LetterType.CUSTOM)
    pdf = asyncio.run(LettersShard()._generate_export(letter, ExportFormat.PDF))
    assert pdf.startswith(b"%PDF-")
    assert "".join(chunks) == body
    assert max(map(len, chunks)) <= 1024
