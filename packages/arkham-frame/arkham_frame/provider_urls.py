"""Bind outbound provider credentials to destinations chosen by the operator."""

import os

import httpx


def provider_origin(endpoint: str) -> tuple[str, str, int | None]:
    """Use the HTTP client's URL parser for both validation and origin comparison."""
    if not isinstance(endpoint, str) or not endpoint or any(
        char.isspace() or ord(char) < 32 or char in "\\?#" for char in endpoint
    ):
        raise ValueError("Provider endpoint must be an HTTP(S) URL without credentials, query or fragment")
    try:
        url = httpx.URL(endpoint)
    except httpx.InvalidURL as exc:
        raise ValueError("Invalid provider endpoint URL") from exc
    if url.scheme not in {"http", "https"} or not url.host or url.userinfo:
        raise ValueError("Provider endpoint must be an HTTP(S) URL without credentials, query or fragment")
    return url.scheme, url.host, url.port


_PROVIDER_KEYS = {
    ("https", "api.openai.com", None): "OPENAI_API_KEY",
    ("https", "openrouter.ai", None): "OPENROUTER_API_KEY",
    ("https", "api.together.xyz", None): "TOGETHER_API_KEY",
    ("https", "api.together.ai", None): "TOGETHER_API_KEY",
    ("https", "api.groq.com", None): "GROQ_API_KEY",
    ("https", "api.anthropic.com", None): "ANTHROPIC_API_KEY",
}


def llm_credential(endpoint: str, configured_endpoint: str) -> tuple[str | None, str | None]:
    """A generic key belongs to the explicitly configured origin. Named keys belong to their providers."""
    origin = provider_origin(endpoint)
    if configured_endpoint and origin == provider_origin(configured_endpoint):
        key = os.environ.get("LLM_API_KEY")
        if key:
            return "LLM_API_KEY", key
    name = _PROVIDER_KEYS.get(origin)
    if name and (key := os.environ.get(name)):
        return name, key
    return None, None


def embedding_credential(configured_llm_endpoint: str) -> tuple[str, str | None]:
    """Resolve the key for the explicitly configured embedding service."""
    endpoint = os.environ.get("EMBED_API_URL", "")
    if not endpoint:
        return "", None
    provider_origin(endpoint)
    key = os.environ.get("EMBED_API_KEY")
    if not key:
        _, key = llm_credential(endpoint, configured_llm_endpoint)
    return endpoint.rstrip("/"), key
