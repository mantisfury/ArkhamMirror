"""Cross-shard graph requests use the same app and the caller's session."""
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.testclient import TestClient

from arkham_shard_graph.api import router


def test_sibling_routes_recheck_auth_and_ignore_remote_location_and_private_headers():
    app = FastAPI()
    app.include_router(router)
    visits = []

    @app.get("/api/claims/")
    async def claims(request: Request):
        visits.append(request.headers)
        if request.headers.get("authorization") != "Bearer sample":
            raise HTTPException(401)
        return {"total": 3}

    @app.get("/api/patterns/")
    async def patterns():
        return RedirectResponse("/marker")

    @app.get("/marker")
    async def marker():
        raise AssertionError("No redirects are allowed")

    with TestClient(app) as client:
        anonymous = client.get("/api/graph/sources/status")
        assert not anonymous.json()["sources"]["claims"]["available"]
        client.cookies.set("private", "synthetic")
        allowed = client.get("/api/graph/sources/status", headers={
            "Authorization": "Bearer sample", "Host": "example.invalid",
            "X-Tenant-ID": "untrusted-input",
        })
        sources = allowed.json()["sources"]
        assert sources["claims"]["available"] and sources["claims"]["count"] == 3
        assert not sources["patterns"]["available"]
    assert len(visits) == 2
    assert "authorization" not in visits[0]
    assert "cookie" not in visits[1] and "x-tenant-id" not in visits[1]
    assert visits[1]["host"] == "localhost"
