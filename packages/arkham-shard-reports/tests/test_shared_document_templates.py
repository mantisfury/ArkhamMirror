"""Regression coverage for the Reports and Letters consumers of the optional Templates shard."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from arkham_frame.auth.dependencies import current_active_user, get_async_session
from arkham_frame.middleware.tenant import get_current_tenant_id


@pytest.fixture(params=["reports", "letters"])
def document_app(request, tmp_path):
    kind = request.param
    api = pytest.importorskip(f"arkham_shard_{kind}.api")
    models = pytest.importorskip("arkham_shard_templates.models")
    if kind == "reports":
        from arkham_shard_reports.shard import ReportsShard
        documents = ReportsShard()
    else:
        from arkham_shard_letters.shard import LettersShard
        documents = LettersShard()

    app = FastAPI()
    app.include_router(api.router)
    documents._db = AsyncMock()
    setattr(app.state, f"{kind}_shard", documents)
    tenant_id = uuid4()
    template = models.Template(
        id="tpl_test", name="Form", template_type="REPORT" if kind == "reports" else "LETTER",
        content="Dear {{ recipient }}",
    )

    async def get_template(template_id):
        assert get_current_tenant_id() == tenant_id
        return template if template_id == template.id else None

    async def render_template(template_id, payload):
        assert get_current_tenant_id() == tenant_id
        assert payload.data == {"recipient": "Alex"}
        return SimpleNamespace(rendered_content="Dear Alex")

    app.state.templates_shard = SimpleNamespace(
        list_templates=AsyncMock(return_value=([template], 1)),
        get_template=AsyncMock(side_effect=get_template),
        render_template=AsyncMock(side_effect=render_template),
    )
    tenant = SimpleNamespace(id=tenant_id, is_active=True)
    session = SimpleNamespace(get=AsyncMock(return_value=tenant))
    app.dependency_overrides[get_async_session] = lambda: session
    return TestClient(app), kind, documents, tenant_id


def test_shared_template_access(document_app):
    client, kind, documents, tenant_id = document_app
    prefix = f"/api/{kind}"
    body = {"template_id": "tpl_test", "title": "Test", "placeholder_values": {"recipient": "Alex"}}
    assert client.get(prefix + "/templates/shared").status_code == 401
    assert client.get(prefix + "/templates/shared/tpl_test").status_code == 401
    assert client.post(prefix + "/from-shared-template", json=body).status_code == 401

    principal = SimpleNamespace(role="viewer", tenant_id=tenant_id)
    client.app.dependency_overrides[current_active_user] = lambda: principal
    response = client.get(prefix + "/templates/shared?limit=3")
    assert response.status_code == 200
    assert response.json()["templates"][0]["id"] == "tpl_test"
    options = client.app.state.templates_shard.list_templates.await_args.kwargs
    assert options["page_size"] == 3
    assert options["filters"].is_active is True
    assert options["filters"].template_type.value == ("REPORT" if kind == "reports" else "LETTER")
    assert client.get(prefix + "/templates/shared/tpl_test").json()["id"] == "tpl_test"
    assert client.get(prefix + "/templates/shared/missing").status_code == 404
    assert client.post(prefix + "/from-shared-template", json=body).status_code == 403
    documents._db.execute.assert_not_awaited()

    principal.role = "analyst"
    response = client.post(prefix + "/from-shared-template", json=body)
    assert response.status_code == 200
    result = response.json()
    insert = documents._db.execute.await_args_list[0].args[1]
    if kind == "reports":
        assert insert["tenant_id"] == str(tenant_id)
        assert result["status"] == "completed"
        assert result["file_path"] == f"/api/reports/{result['id']}/download"
        report_html = documents._db.execute.await_args.args[1]["artifact"].decode("utf-8")
        assert "Dear Alex" in report_html
        assert "System Context" not in report_html
    else:
        assert str(tenant_id) == insert[-1]
        assert result["content"] == "Dear Alex"


def test_failed_shared_render_creates_no_document(document_app):
    client, kind, documents, tenant_id = document_app
    client.app.dependency_overrides[current_active_user] = lambda: SimpleNamespace(
        role="analyst", tenant_id=tenant_id
    )
    client.app.state.templates_shard.render_template.side_effect = ValueError("Restricted operation")
    url = f"/api/{kind}/from-shared-template"
    body = {"template_id": "tpl_test", "title": "Test"}
    assert client.post(url, json=body).status_code == 400
    assert client.post(url, json={**body, "template_id": "missing"}).status_code == 404
    del client.app.state.templates_shard
    assert client.post(url, json=body).status_code == 503
    documents._db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_shared_report_markup_is_safe_for_each_exporter(tmp_path):
    from pypdf import PdfReader

    from arkham_shard_reports.models import Report, ReportType
    from arkham_shard_reports.shard import ReportsShard

    title = "Review <Draft> & status"
    name = "<b>Form</b> & copies"
    rendered = (
        '<p><strong title="tooltip">Status</strong> for Alice &amp; Co.</p>'
        '<p><img src="missing-portrait.png" alt="portrait">Next paragraph</p>'
    )
    report = Report(id="item", report_type=ReportType.CUSTOM, title=title)
    data = {"content": {"template_name": name, "rendered_content": rendered}}
    report_shard = ReportsShard()

    html_file = tmp_path / "case.html"
    await report_shard._generate_html(str(html_file), report, data)
    markup = html_file.read_text(encoding="utf-8")
    assert "<strong>Status</strong> for Alice &amp; Co." in markup
    assert "missing-portrait.png" not in markup and "tooltip" not in markup
    assert "Review &lt;Draft&gt; &amp; status" in markup
    assert "&lt;b&gt;Form&lt;/b&gt; &amp; copies" in markup

    pdf_file = tmp_path / "case.pdf"
    await report_shard._generate_pdf(str(pdf_file), report, data)
    page_text = PdfReader(pdf_file).pages[0].extract_text()
    assert title in page_text and name in page_text
    assert "Status for Alice & Co." in page_text and "Next paragraph" in page_text
