"""Security and upgrade invariants of the public Templates router."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jinja2.sandbox import ImmutableSandboxedEnvironment

from arkham_frame.auth.dependencies import get_async_session
from arkham_frame.middleware.tenant import get_current_tenant_id, set_current_tenant_id
from arkham_shard_templates.api import router
from arkham_shard_templates.models import TemplateRenderRequest


BASE = "/api/templates"


def new_template(client, content="Hello {{ name }}"):
    response = client.post(BASE + "/", json={"name": "Letter", "template_type": "LETTER", "content": content})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def test_every_route_requires_login():
    application = FastAPI()
    application.include_router(router)
    with TestClient(application) as unauthenticated:
        for route in router.routes:
            path = route.path.replace("{template_id}", "sample").replace("{version_id}", "revision")
            for method in route.methods:
                result = unauthenticated.request(method, path, json={})
                assert result.status_code == 401, (method, path, result.text)


def test_viewer_can_read_but_cannot_modify_or_execute(client, user):
    template = new_template(client)
    user.role = "viewer"
    assert client.get(BASE + "/" + template).status_code == 200
    for route in router.routes:
        path = route.path.replace("{template_id}", template).replace("{version_id}", "revision")
        for method in route.methods - {"GET", "HEAD"}:
            assert client.request(method, path, json={}).status_code == 403, (method, path)


@pytest.mark.parametrize("tenant_state", ["inactive", "missing", "unassigned"])
def test_user_needs_active_tenant(app, client, user, tenant_state):
    session = AsyncMock()
    session.get.return_value = None if tenant_state == "missing" else SimpleNamespace(id=user.tenant_id, is_active=False)
    if tenant_state == "unassigned":
        user.tenant_id = None
    app.dependency_overrides[get_async_session] = lambda: session
    assert client.get(BASE + "/").status_code == 403


def test_tenants_are_isolated_across_templates_versions_and_statistics(client, user):
    owner = user.tenant_id
    template = new_template(client)
    path = BASE + "/" + template
    version = client.get(path + "/versions").json()[0]["id"]
    assert client.post(path + "/render", json={"data": {"name": "Ada"}}).status_code == 200
    user.tenant_id = uuid4()

    assert client.get(BASE + "/", headers={"X-Tenant-ID": str(owner)}).json()["items"] == []
    assert client.get(BASE + "/count").json()["count"] == 0
    stats = client.get(BASE + "/stats").json()
    assert (stats["total_versions"], stats["total_renders"], stats["recent_templates"]) == (0, 0, [])
    assert all(item["count"] == 0 for item in client.get(BASE + "/types").json())
    for suffix in ["", "/versions", "/versions/" + version, "/placeholders"]:
        assert client.get(path + suffix).status_code == 404
    for suffix in ["/render", "/preview", "/activate", "/deactivate", "/versions", "/restore/" + version]:
        assert client.post(path + suffix, json={}).status_code == 404
    assert client.put(path, json={"name": "Foreign"}).status_code == 404
    assert client.delete(path).status_code == 404
    for action in ["activate", "deactivate", "delete"]:
        data = client.post(BASE + "/batch/" + action, json={"template_ids": [template]}).json()
        assert (data["processed"], data["failed"]) == (0, 1)
    user.tenant_id = owner
    assert client.get(path).json()["name"] == "Letter"


@pytest.mark.parametrize("content", [
    "{{ items.append('extra') }}",
    "{% for item in items %}{{ loop|attr(field) }}{% endfor %}",
])
def test_sandbox_for_saved_preview_render_and_restore(client, shard, content):
    assert isinstance(shard._jinja_env, ImmutableSandboxedEnvironment)
    template = new_template(client, content)
    path = BASE + "/" + template
    version = client.get(path + "/versions").json()[0]["id"]
    data = {"name": "Ada", "items": ["one"], "field": "_length"}
    compatible = "{% if items %}{% for item in items %}{{ item|upper }}{% endfor %}{% endif %}"
    assert client.put(path, json={"content": compatible}).status_code == 200
    assert client.post(path + "/render", json={"data": data}).json()["rendered_content"] == "ONE"
    assert client.post(path + "/restore/" + version).status_code == 200
    for action, body in [("/render", {"data": data}), ("/preview", data)]:
        response = client.post(path + action, json=body)
        assert response.status_code == 400
        assert response.json()["detail"] == "This template uses a restricted operation."


@pytest.mark.parametrize("content", [
    "{% for item in items %}{{ loop._length }}{% endfor %}",
    "{% if show %}{{ item|attr('_note') }}{% endif %}",
])
def test_rejected_source_does_not_create_or_change_any_version(client, content):
    path = BASE + "/" + new_template(client)
    before = client.get(path).json()
    versions = client.get(path + "/versions").json()
    body = {"name": "Changed", "template_type": "LETTER", "content": content}
    for response in (client.post(BASE + "/", json=body), client.put(path, json=body)):
        assert response.status_code == 400
        assert response.json()["detail"] == "This template uses a restricted operation."
    assert client.get(BASE + "/count").json()["count"] == 1
    assert client.get(path).json() == before
    assert client.get(path + "/versions").json() == versions


def test_legacy_restricted_source_is_preserved_and_can_be_repaired(client, shard):
    template = new_template(client)
    path = BASE + "/" + template
    version = client.get(path + "/versions").json()[0]["id"]
    content = "{% for item in items %}{{ loop._length }}{% endfor %}"
    # Simulate rows written before source validation was introduced.
    asyncio.run(shard._db.execute(
        "UPDATE arkham_templates SET content = :content WHERE id = :id",
        {"content": content, "id": template},
    ))
    asyncio.run(shard._db.execute(
        "UPDATE arkham_template_versions SET content = :content WHERE id = :id",
        {"content": content, "id": version},
    ))
    assert client.post(path + "/deactivate").status_code == 200
    before = client.get(path).json()
    for action, body in [("/activate", {}), ("/versions", {}), ("/render", {"data": {}}), ("/preview", {})]:
        response = client.post(path + action, json=body)
        assert response.status_code == 400
        assert response.json()["detail"] == "This template uses a restricted operation."
    assert client.put(path, json={"is_active": True}).status_code == 400
    assert client.get(path).json() == before
    assert len(client.get(path + "/versions").json()) == 1

    repaired = client.put(path, json={"content": "{{ item['_label']|upper }}", "is_active": True})
    assert repaired.status_code == 200
    versions = client.get(path + "/versions").json()
    assert client.post(path + "/restore/" + version).status_code == 400
    assert client.get(path).json() == repaired.json()
    assert client.get(path + "/versions").json() == versions
    assert client.get(path + "/versions/" + version).json()["content"] == content
    rendered = client.post(path + "/render", json={"data": {"item": {"_label": "case"}}})
    assert rendered.json()["rendered_content"] == "CASE"


def test_non_json_values_stay_outside_the_renderer(client, shard):
    template = new_template(client)
    with pytest.raises(ValueError, match="JSON values"):
        asyncio.run(shard.render_template(template, TemplateRenderRequest(data={"name": object()})))


def test_unowned_rows_are_preserved_and_hidden(client, shard):
    template = new_template(client)
    params = {"id": template}
    asyncio.run(shard._db.execute("UPDATE arkham_templates SET tenant_id = NULL WHERE id = :id", params))
    assert client.get(BASE + "/" + template).status_code == 404
    assert client.get(BASE + "/stats").json()["total_versions"] == 0
    # Even a version whose old owner is still recorded cannot reveal an unassigned parent.
    assert asyncio.run(shard.get_versions(template)) == []
    stored = asyncio.run(shard._db.fetch_one("SELECT content FROM arkham_templates WHERE id = :id", params))
    assert stored["content"] == "Hello {{ name }}"


def test_missing_tenant_context_never_falls_back_to_global_queries(shard):
    previous = get_current_tenant_id()
    try:
        set_current_tenant_id(None)
        with pytest.raises(RuntimeError, match="No tenant context"):
            asyncio.run(shard.list_templates())
    finally:
        set_current_tenant_id(previous)
