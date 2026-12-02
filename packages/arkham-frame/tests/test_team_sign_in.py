"""Verify the permanent team transition with real sessions and account updates."""
import secrets

import httpx
import pytest
from fastapi import Depends, FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from arkham_frame.auth import bootstrap, dependencies, team
from arkham_frame.auth.access import require_api_access
from arkham_frame.auth.router import router


@pytest.mark.asyncio
async def test_team_activation_keeps_personal_sign_in_controls(release_db_url, monkeypatch):
    engine = create_async_engine(release_db_url)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(dependencies, "engine", engine)
    monkeypatch.setattr(dependencies, "async_session_maker", maker)
    monkeypatch.setattr(bootstrap, "async_session_maker", maker)

    app = FastAPI(dependencies=[Depends(require_api_access)])
    app.include_router(router)
    app.include_router(team.router)
    owner_password, member_password = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("CREATE SCHEMA arkham_frame"))
            await conn.execute(text("CREATE TABLE arkham_frame.documents (id text PRIMARY KEY)"))
            await conn.execute(text("""CREATE TABLE arkham_frame.projects (
                id text PRIMARY KEY, name text, tenant_id uuid, settings jsonb)"""))

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://test/api/") as api:
            setup = await api.post("auth/setup", json={
                "tenant_name": "Local", "tenant_slug": "local", "admin_email": "owner@example.org",
                "admin_password": owner_password, "setup_token": await bootstrap.issue_token(),
            })
            setup.raise_for_status()

            async def login(email, password):
                result = await api.post("auth/jwt/login", data={"username": email, "password": password})
                result.raise_for_status()
                return {"Authorization": "Bearer " + result.json()["access_token"]}

            owner = await login("owner@example.org", owner_password)
            email = "member@example.org"
            account = await api.post("auth/tenant/users", headers=owner,
                                     json={"email": email, "password": member_password})
            account.raise_for_status()
            user_id = account.json()["id"]
            member = await login(email, member_password)

            # Upgrade from the local-only schema preserves logins and keeps teams off.
            async with engine.begin() as conn:
                await conn.execute(text("ALTER TABLE arkham_auth.installation DROP COLUMN team_enabled"))
            await dependencies.create_db_and_tables()
            for who, body, code in (
                (owner, {"confirm": False}, 400),
                (owner, {"confirm": True}, 403),
                (owner, {"confirm": True, "current_password": member_password}, 403),
                (member, {"confirm": True, "current_password": member_password}, 403),
            ):
                assert (await api.post("team/enable", headers=who, json=body)).status_code == code

            assert (await api.get("team/status", headers=member)).json()["enabled"] is False
            async with maker() as db:
                assert await db.scalar(text("SELECT to_regclass('arkham_auth.team_assignments')")) is None

            activation = await api.post("team/enable", headers=owner, json={
                "confirm": True, "current_password": owner_password,
            })
            activation.raise_for_status()
            assert (await api.get("team/status", headers=member)).status_code == 401
            assert (await api.get("team/status", headers=owner)).json()["enabled"] is True

            member = await login(email, member_password)
            await dependencies.create_db_and_tables()
            assert (await api.get("team/projects", headers=member)).json() == {"items": []}
            assert (await api.post("auth/session/activity", headers=member)).status_code == 204
            assert (await api.get("auth/tenant/users", headers=member)).status_code == 403
            assert (await api.post("auth/jwt/logout", headers=member)).status_code == 204
            assert (await api.get("team/projects", headers=member)).status_code == 401

            first = await login(email, member_password)
            second = await login(email, member_password)
            updated = secrets.token_urlsafe(24)
            for fields, code in (
                ({"password": updated}, 403),
                ({"current_password": member_password, "password": "elevenchars"}, 422),
                ({"current_password": member_password, "password": updated}, 200),
            ):
                assert (await api.patch("auth/users/me", headers=first, json=fields)).status_code == code
            for who in (first, second):
                assert (await api.get("team/projects", headers=who)).status_code == 401

            member = await login(email, updated)
            change = await api.patch(f"auth/tenant/users/{user_id}", headers=owner, json={"role": "admin"})
            change.raise_for_status()
            assert (await api.get("team/projects", headers=member)).status_code == 401
            admin = await login(email, updated)
            assert (await api.get("team/access", headers=admin)).status_code == 200
            assert (await api.get("auth/tenant/users", headers=admin)).status_code == 403
            async with maker.begin() as db:
                await db.execute(text("""
                    UPDATE arkham_auth.login_sessions SET idle_until=clock_timestamp()
                    WHERE user_id=:member
                """), {"member": user_id})
            assert (await api.post("auth/session/activity", headers=admin)).status_code == 401
            assert (await api.get("team/access", headers=admin)).status_code == 401
            assert (await api.get("auth/me", headers=owner)).status_code == 200
    finally:
        await engine.dispose()
