"""HTTP clients for calls to another route in the same application."""
import httpx


def sibling_api_client(app, authorization: str | None, *, timeout: float, peer=None) -> httpx.AsyncClient:
    """Apply each destination route's own authentication without opening a network socket."""
    if app is None:
        raise RuntimeError("The local application is unavailable")
    headers = {"Authorization": authorization} if authorization else {}
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=peer or ("127.0.0.1", 0), raise_app_exceptions=False),
        base_url="http://localhost",
        headers=headers,
        timeout=timeout,
        follow_redirects=False,
        trust_env=False,
    )
