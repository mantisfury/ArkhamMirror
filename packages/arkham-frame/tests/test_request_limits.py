"""Exercise the actual ASGI boundary with small, harmless requests."""
import httpx
import pytest
from fastapi import FastAPI, Request

from arkham_frame.middleware.request_limits import RequestLimitsMiddleware


@pytest.mark.asyncio
async def test_limits_are_applied_before_endpoint_work():
    keys = []

    async def count(key, limit, window):
        keys.append(key)
        return keys.count(key) == 1, 1, None

    app = FastAPI()
    app.add_middleware(RequestLimitsMiddleware, max_bytes=8, check=count)

    @app.post("/api/{path:path}")
    async def size(request: Request):
        return len(await request.body())

    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 8000))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.post("/api/documents", content=b"ninebytes")).status_code == 413
        assert not keys
        assert (await client.post("/api/auth/jwt/login", content=b"test")).json() == 4
        res = await client.post("/api/auth/jwt/login", headers={"X-Forwarded-For": "other"})
        assert res.status_code == 429 and res.headers["retry-after"]
        assert (await client.post("/api/team/enable")).status_code == 429
        assert keys == ["authentication:127.0.0.1"] * 3
        async def chunks():
            yield b"12345"
            yield b"56789"
        res = await client.post("/api/ingest/upload", content=chunks(),
                                headers={"Content-Type": "multipart/form-data; boundary=example"})
        assert res.status_code == 413
        assert keys[-1] == "upload:127.0.0.1"


@pytest.mark.asyncio
async def test_counter_outage_denies_api_traffic():
    async def unavailable(*args):
        raise RuntimeError("unavailable")

    app = FastAPI()
    app.add_middleware(RequestLimitsMiddleware, check=unavailable)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/api/example")).status_code == 503
