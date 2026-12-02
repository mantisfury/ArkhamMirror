"""Settings export, backup and profile roundtrip against real PostgreSQL."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

from fastapi import FastAPI
import httpx
import pytest

from arkham_frame.middleware.tenant import get_current_tenant_id, set_current_tenant_id
from arkham_frame.services.database import DatabaseService
from arkham_shard_settings.api import require_local_installation_owner
from arkham_shard_settings.shard import SettingsShard


@pytest.mark.asyncio
async def test_owner_preferences_roundtrip(release_db_url):
    config = SimpleNamespace(
        configured_llm_endpoint="",
        database_url=release_db_url.set(drivername="postgresql").render_as_string(hide_password=False)
    )
    db = DatabaseService(config)
    await db.initialize()
    previous = get_current_tenant_id()
    set_current_tenant_id(uuid.uuid4())
    try:
        app = FastAPI()
        app.dependency_overrides[require_local_installation_owner] = lambda: None
        frame = SimpleNamespace(app=app, config=config, get_service={
            "database": db, "events": AsyncMock(),
        }.get)
        shard = SettingsShard()
        await shard.initialize(frame)
        app.include_router(shard.get_routes())
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test/api/settings/"
        ) as api:
            initial = (await api.get("export")).json()
            theme = "appearance.theme"
            assert "llm.endpoint" not in initial["settings"]
            current = initial["settings"][theme]
            changed = "light" if current != "light" else "dark"
            backup = await api.post("backup", json={"name": "Saved"})
            assert backup.is_success, backup.text
            backup_id = backup.json()["id"]
            response = await api.post("profiles", json={"name": "New", "settings": {theme: changed}})
            profile_id = response.json()["id"]
            assert (await api.post(f"profiles/{profile_id}/apply")).is_success
            assert (await api.get(theme)).json()["value"] == changed
            portable = (await api.get("export")).json()
            assert portable["profiles"][0]["settings"] == {theme: changed}
            assert (await api.post(f"restore/{backup_id}")).is_success
            assert (await api.get(theme)).json()["value"] == current
            invalid = {"settings": {theme: changed, "llm.endpoint": ""}}
            assert (await api.post("import", json=invalid)).status_code == 400
            assert (await api.get(theme)).json()["value"] == current
            assert (await api.delete(f"profiles/{profile_id}")).is_success
            imported = await api.post("import", json=portable)
            assert imported.is_success, imported.text
            assert imported.json()["profiles_imported"] == 1
            assert (await api.get(theme)).json()["value"] == changed
            assert (await api.delete(f"backups/{backup_id}")).is_success
            assert (await api.post(f"restore/{backup_id}")).status_code == 404
            set_current_tenant_id(uuid.uuid4())
            assert (await api.get("profiles")).json() == []
    finally:
        set_current_tenant_id(previous)
        await db.shutdown()
