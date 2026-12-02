"""Local sign-in policies against disposable PostgreSQL and the real login routes."""
import secrets

import httpx
import pytest
from fastapi import Depends, FastAPI
from fastapi_users.jwt import generate_jwt
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from arkham_frame.auth import bootstrap, dependencies
from arkham_frame.auth.access import require_api_access
from arkham_frame.auth.router import router


@pytest.mark.asyncio
async def test_signins_revoke_expire_and_require_fresh_authority(release_db_url, monkeypatch):
    engine = create_async_engine(release_db_url)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(dependencies, "engine", engine)
    monkeypatch.setattr(dependencies, "async_session_maker", maker)
    monkeypatch.setattr(bootstrap, "async_session_maker", maker)
    app = FastAPI(dependencies=[Depends(require_api_access)])
    app.include_router(router)
    password = secrets.token_urlsafe(24)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://test/api/auth/") as client:
            response = await client.post("setup", json={
                "tenant_name": "Local", "tenant_slug": "local", "admin_email": "owner@example.org",
                "admin_password": password, "setup_token": await bootstrap.issue_token()
            })
            response.raise_for_status()

            async def login(name):
                data = {"username": name + "@example.org", "password": password}
                response = await client.post("jwt/login", data=data)
                response.raise_for_status()
                return {"Authorization": "Bearer " + response.json()["access_token"]}

            async def expect(header, code):
                assert (await client.get("me", headers=header)).status_code == code

            owner = await login("owner")
            owner_id = (await client.get("me", headers=owner)).json()["id"]
            for update in ({"role": "viewer"}, {"is_active": False}):
                r = await client.patch(f"tenant/users/{owner_id}", headers=owner, json=update)
                assert r.status_code == 409
                r = await client.patch(f"users/{owner_id}", headers=owner, json=update)
                assert r.status_code == 403
            r = await client.patch("users/me", headers=owner, json={"role": "viewer"})
            assert r.json()["role"] == "admin"
            assert (await client.delete(f"users/{owner_id}", headers=owner)).status_code == 403
            invalid = await client.post("tenant/users", headers=owner, json={
                "email": "user@example.org", "password": "short"
            })
            assert invalid.status_code == 422
            new = await client.post("tenant/users", headers=owner, json={
                "email": "user@example.org", "password": password
            })
            new.raise_for_status()
            assert new.json()["role"] == "viewer"
            member = new.json()["id"]
            old = generate_jwt({"sub": member, "aud": ["fastapi-users:auth"]},
                               dependencies.SECRET_KEY, 3600)
            await expect({"Authorization": "Bearer " + old}, 401)

            first, second = await login("user"), await login("user")
            assert first != second
            assert (await client.post("jwt/logout", headers=first)).status_code == 204
            await expect(first, 401)
            await expect(second, 200)
            await dependencies.create_db_and_tables()  # idempotent startup on an existing installation
            await expect(first, 401)
            await expect(second, 200)

            async def change(**updates):
                result = await client.patch(f"tenant/users/{member}", headers=owner, json=updates)
                result.raise_for_status()

            await change(role="analyst")
            await expect(second, 401)
            third = await login("user")
            await change(is_active=False)
            await change(is_active=True)
            await expect(third, 401)
            fourth, fifth = await login("user"), await login("user")
            previous, password = password, secrets.token_urlsafe(24)
            rejected = await client.patch("users/me", headers=fourth, json={"password": password})
            assert rejected.status_code == 403
            await expect(fourth, 200)
            updated = await client.patch("users/me", headers=fourth, json={
                "password": password, "current_password": previous
            })
            updated.raise_for_status()
            await expect(fourth, 401)
            await expect(fifth, 401)
            await expect(await login("user"), 200)

            async def shift(seconds):
                async with maker.begin() as db:
                    await db.execute(text("""
                        UPDATE arkham_auth.login_sessions
                        SET idle_until=clock_timestamp() + :seconds * interval '1 second'
                        WHERE user_id<>:member
                    """), {"seconds": seconds, "member": member})

            async def deadline():
                async with maker() as db:
                    return await db.scalar(text("""
                        SELECT idle_until FROM arkham_auth.login_sessions WHERE user_id<>:member
                    """), {"member": member})

            await shift(30)
            before = await deadline()
            await expect(owner, 200)
            assert await deadline() == before  # GET traffic cannot keep a login active
            assert (await client.post("session/activity", headers=owner)).status_code == 204
            assert (await deadline() - before).total_seconds() > 800
            await shift(-1)
            await expect(owner, 401)
            assert (await client.post("session/activity", headers=owner)).status_code == 401
    finally:
        await engine.dispose()
