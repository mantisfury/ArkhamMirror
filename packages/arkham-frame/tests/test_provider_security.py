"""Provider selection, persistence and credential ownership without external calls."""
from functools import partial
from unittest.mock import AsyncMock

import httpx
import pytest

from arkham_frame.provider_urls import llm_credential, provider_origin
from arkham_frame.services.config import ConfigService
from arkham_frame.services.llm import LLMService


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.delenv("CONFIG_PATH", raising=False)
    monkeypatch.setenv("LLM_ENDPOINT", "https://approved.invalid/v1")
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_API_KEY", "test-provider-key")
    return ConfigService()


def test_credentials_follow_their_own_provider(configured):
    base = configured.configured_llm_endpoint
    assert llm_credential("https://APPROVED.invalid:443/v1", base) == ("LLM_API_KEY", "test-key")
    assert llm_credential("https://api.openai.com/v1", base) == ("OPENAI_API_KEY", "test-provider-key")
    assert llm_credential("https://separate.invalid/v1", base) == (None, None)
    assert llm_credential("http://approved.invalid/v1", base) == (None, None)
    assert llm_credential("https://approved.invalid:8443/v1", base) == (None, None)
    assert llm_credential("http://localhost:1234/v1", "") == (None, None)


@pytest.mark.parametrize("endpoint", [
    "https://name:password@approved.invalid/v1", "https://approved.invalid/v1?token=sample",
    "https://approved.invalid/v1#fragment", "file:///example", "relative/provider",
])
def test_endpoints_require_plain_http_urls(endpoint):
    with pytest.raises(ValueError):
        provider_origin(endpoint)


@pytest.mark.asyncio
async def test_service_keeps_unapproved_saved_destination_off_the_wire(configured, monkeypatch):
    requests = []

    def models(request):
        requests.append(request)
        return httpx.Response(200, json={"data": [{"id": "test-model"}]})

    def saved_value(query, params):
        if params["key"] == "llm.endpoint":
            return {"value": "https://previous.invalid/v1"}
        return None

    db = AsyncMock()
    db.fetch_one.side_effect = saved_value
    client = partial(httpx.AsyncClient, transport=httpx.MockTransport(models))
    monkeypatch.setattr(httpx, "AsyncClient", client)

    service = LLMService(configured, db=db)
    await service.initialize()
    assert service.is_available()
    assert service.get_model() == "test-model"
    assert service.get_api_key_source() == "LLM_API_KEY"
    assert [(r.url.host, r.headers.get("authorization")) for r in requests] == [
        ("approved.invalid", "Bearer test-key")
    ]
    await service.shutdown()

    with pytest.raises(ValueError, match="LLM_ENDPOINT"):
        configured.set("llm_endpoint", "https://another.invalid/v1")

    configured.set("llm_endpoint", configured.get_local_ollama_default())
    await service.initialize()
    assert service.is_available()
    assert service.get_api_key_source() is None
    assert "authorization" not in requests[-1].headers
    assert requests[-1].url.host == httpx.URL(configured.get_local_ollama_default()).host
    await service.shutdown()

def test_embedding_key_matches_the_explicit_embedding_origin(monkeypatch):
    from arkham_frame.provider_urls import embedding_credential

    monkeypatch.setenv("LLM_API_KEY", "primary-example")
    monkeypatch.delenv("EMBED_API_KEY", raising=False)
    monkeypatch.delenv("EMBED_API_URL", raising=False)
    primary = "https://case-llm.invalid/v1"
    assert embedding_credential(primary) == ("", None)
    other = "https://embeddings.invalid/v1"
    monkeypatch.setenv("EMBED_API_URL", other)
    assert embedding_credential(primary) == (other, None)
    monkeypatch.setenv("EMBED_API_KEY", "embedding-example")
    assert embedding_credential(primary) == (other, "embedding-example")
    monkeypatch.delenv("EMBED_API_KEY")
    monkeypatch.setenv("EMBED_API_URL", primary)
    assert embedding_credential(primary) == (primary, "primary-example")

def test_service_status_omits_connection_addresses(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from arkham_frame import main
    from arkham_frame.api.health import router

    llm = Mock()
    llm.is_available.return_value = True
    llm.get_endpoint.return_value = "https://example.invalid/v1?token=synthetic"
    frame = SimpleNamespace(
        config=SimpleNamespace(database_url="postgresql://user@db/case?password=synthetic"),
        db=object(), vectors=None, llm=llm, workers=None, shards={},
    )
    monkeypatch.setattr(main, "get_frame", lambda: frame)
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        response = client.get("/api/status")
    assert response.status_code == 200
    services = response.json()["services"]
    assert services["database"] == {"available": True}
    assert services["llm"] == {"available": True}
    assert "synthetic" not in response.text
