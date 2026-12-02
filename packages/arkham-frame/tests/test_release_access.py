"""Release regressions for default API policy, operative setup and static serving."""

import asyncio
import secrets
import uuid

import httpx
import pytest
from fastapi import APIRouter, Depends, FastAPI
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.routing import Route

from arkham_frame.auth import bootstrap, dependencies
from arkham_frame.auth.access import require_api_access
from arkham_frame.auth.models import Base, Installation, Tenant, User
from arkham_frame.auth.router import router as auth_router
from arkham_frame.api.health import router as health_router
from arkham_frame.main import ShellStaticFiles, mount_shard_router, unmount_shard_router
from arkham_frame.middleware.tenant import get_current_tenant_id


def guarded_app():
    app = FastAPI(dependencies=[Depends(require_api_access)])
    app.state.shard_routes = {}
    app.include_router(health_router)
    app.include_router(auth_router)
    return app


def casework_router():
    router = APIRouter()

    @router.get("/api/legacy-fixture")
    async def casework():
        return {"tenant": str(get_current_tenant_id())}

    return router


@pytest.mark.asyncio
async def test_reload_uses_the_same_guard_and_keeps_ui_fallback_last(tmp_path):
    app = guarded_app()
    (tmp_path / "index.html").write_text("Shell", encoding="utf-8")
    (tmp_path / "icon.txt").write_text("icon", encoding="utf-8")
    app.mount("/", ShellStaticFiles(directory=tmp_path), name="shell")
    app.state.shell_mount = app.routes[-1]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for _ in range(2):
            mount_shard_router(app, "fixture", casework_router())
            assert (await client.get("/api/legacy-fixture")).status_code == 401
            assert (await client.get("/api/health")).json() == {"status": "healthy"}
            assert (await client.get("/icon.txt")).text == "icon"
            assert (await client.get("/")).text == "Shell"
            assert (await client.get("/cases/fixture")).text == "Shell"
            unmount_shard_router(app, "fixture")
            assert (await client.get("/api/legacy-fixture")).status_code == 404
    router = APIRouter()
    router.routes.append(Route("/raw", endpoint=lambda request: None))
    with pytest.raises(ValueError, match="Unsupported API route"):
        mount_shard_router(app, "fixture", router)


@pytest.mark.asyncio
async def test_bootstrap_and_real_bearer_policy(release_db_url, monkeypatch):
    engine = create_async_engine(release_db_url)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(dependencies, "engine", engine)
    monkeypatch.setattr(dependencies, "async_session_maker", maker)
    monkeypatch.setattr(bootstrap, "async_session_maker", maker)
    app = guarded_app()
    mount_shard_router(app, "fixture", casework_router())
    scoped = APIRouter()

    async def fixture_read():
        return {"tenant": str(get_current_tenant_id())}

    # A new handler in a reviewed module still needs its own tenant dependency.
    fixture_read.__module__ = "arkham_shard_reports.api"
    scoped.add_api_route("/api/reviewed-fixture", fixture_read,
                         dependencies=[Depends(dependencies.require_tenant_user)])
    scoped.add_api_route("/api/unclassified-fixture", fixture_read)
    mount_shard_router(app, "reviewed-fixture", scoped)
    password = secrets.token_urlsafe(24)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            old_token = await bootstrap.issue_token()
            token = await bootstrap.issue_token()
            payload = dict(tenant_name="Release", tenant_slug="release", admin_email="owner@example.org",
                           admin_password=password, setup_token=old_token)
            assert (await client.post("/api/auth/setup", json=payload)).status_code == 403
            assert (await client.get("/api/auth/setup-required")).json() == {"setup_required": True}
            payload["setup_token"] = token
            second = {**payload, "tenant_slug": "second", "admin_email": "second@example.org"}
            attempts = await asyncio.gather(*(client.post("/api/auth/setup", json=x) for x in (payload, second)))
            assert sorted(r.status_code for r in attempts) == [200, 400]
            winner = (payload, second)[next(i for i, response in enumerate(attempts) if response.status_code == 200)]
            assert (await client.get("/api/auth/setup-required")).json() == {"setup_required": False}
            with pytest.raises(ValueError, match="already complete"):
                await bootstrap.issue_token()

            async def login(email):
                response = await client.post("/api/auth/jwt/login", data={"username": email, "password": password})
                assert response.status_code == 200
                return {"Authorization": "Bearer " + response.json()["access_token"]}

            owner = await login(winner["admin_email"])
            me = (await client.get("/api/auth/me", headers=owner)).json()
            assert (await client.get("/api/legacy-fixture", headers=owner)).json() == {"tenant": me["tenant_id"]}
            response = await client.post("/api/auth/tenant/users", headers=owner, json={
                "email": "reader@example.org", "password": password, "role": "viewer",
            })
            assert response.status_code == 200
            viewer = await login("reader@example.org")
            assert (await client.get("/api/auth/me", headers=viewer)).status_code == 200
            assert (await client.get("/api/reviewed-fixture", headers=viewer)).json() == {"tenant": me["tenant_id"]}
            assert (await client.get("/api/unclassified-fixture", headers=viewer)).status_code == 403
            assert (await client.get("/api/legacy-fixture", headers=viewer)).status_code == 403
            assert (await client.post("/api/auth/tenants", headers=owner, json={"name": "Second", "slug": "two"})).status_code == 409
            async with maker.begin() as session:
                session.add(Tenant(name="Existing second organization", slug="two"))
            directory = await client.get("/api/auth/tenants", headers=owner)
            assert directory.status_code == 200
            assert [org["id"] for org in directory.json()] == [me["tenant_id"]]
            assert (await client.get("/api/legacy-fixture", headers=owner)).status_code == 403
            async with maker.begin() as session:
                org = await session.get(Tenant, uuid.UUID(me["tenant_id"]))
                org.is_active = False
            assert (await client.get("/api/auth/audit/stats", headers=owner)).status_code == 403
            assert (await client.get("/api/auth/me", headers=viewer)).status_code == 403
            response = await client.post("/api/auth/jwt/login", data={"username": winner["admin_email"], "password": password})
            assert response.status_code == 400
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("organizations", [1, 2])
async def test_upgrade_keeps_existing_accounts_and_previous_org_boundary(release_db_url, monkeypatch, organizations):
    engine = create_async_engine(release_db_url)
    monkeypatch.setattr(dependencies, "engine", engine)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        # Pre-change installations already have tenant/user tables but no claim.
        async with engine.begin() as conn:
            await conn.exec_driver_sql("CREATE SCHEMA arkham_auth")
            await conn.run_sync(lambda sync: Base.metadata.create_all(sync, tables=[Tenant.__table__, User.__table__]))
        async with maker.begin() as session:
            original = Tenant(name="Original", slug="first")
            session.add(original)
            if organizations > 1:
                session.add(Tenant(name="Archived", slug="archived", is_active=False))
            session.add(User(email="existing@example.org", hashed_password="fixture", tenant=original))
        await dependencies.create_db_and_tables()
        await dependencies.create_db_and_tables()
        async with maker() as session:
            marker = await session.get(Installation, 1)
            assert marker.claimed and marker.token_digest is None
            assert marker.legacy_tenant_id == (original.id if organizations == 1 else None)
            assert await session.scalar(select(User.tenant_id).where(User.email == "existing@example.org")) == original.id
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_project_assignment_survives_restart_and_is_scoped(release_db_url, monkeypatch):
    from types import SimpleNamespace

    from fastapi import Request

    from arkham_frame.api.projects import router
    from arkham_frame.frame import ArkhamFrame
    from arkham_frame.middleware.tenant import set_current_tenant_id
    from arkham_frame.services.database import DatabaseService
    from arkham_frame.services.documents import DocumentService, DocumentError
    from arkham_frame.services.projects import ProjectService
    from arkham_shard_projects.shard import ProjectsShard

    db = DatabaseService(SimpleNamespace(
        database_url=release_db_url.set(drivername="postgresql").render_as_string(hide_password=False)
    ))
    await db.initialize()
    previous_tenant = get_current_tenant_id()
    tenant, owner = uuid.uuid4(), uuid.uuid4()
    try:
        set_current_tenant_id(tenant)
        monkeypatch.setattr("arkham_frame.frame._frame_instance", None)
        frame = ArkhamFrame()
        monkeypatch.setattr("arkham_frame.main.get_frame", lambda: frame)

        async def identity(request: Request):
            request.state.user = SimpleNamespace(id=owner)

        frame.app = FastAPI(dependencies=[Depends(identity)])
        frame.db = db
        frame.documents = DocumentService(db)
        await frame.documents.initialize()
        frame.projects = ProjectService(db)
        await frame.projects.initialize()
        shard = ProjectsShard()
        await shard.initialize(frame)
        frame.app.include_router(router, prefix="/api/projects")
        frame.app.include_router(shard.get_routes())

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=frame.app), base_url="http://test/api/projects/"
        ) as api:
            response = await api.post("", json={"name": "Case A", "create_collections": False})
            assert response.is_success, response.text
            case = response.json()["id"]
            assert (await api.put("active", json={"project_id": case})).json()["project_id"] == case
            restarted = ProjectService(db)
            await restarted.initialize()
            assert restarted.active_project_id == case

            doc = await frame.documents.create_document("test.txt", b"sample", project_id=case)
            assert (await api.get(case + "/stats")).json()["document_count"] == 1
            assert (await api.get(case + "/documents")).json()[0]["document_id"] == doc.id
            assert (await api.get("list?search=case")).json()["items"][0]["document_count"] == 1
            assert (await api.get("options")).json()["total"] == 1
            assert (await api.get(case + "/members")).json() == []
            await db.execute("CREATE SCHEMA arkham_auth")
            await db.execute("CREATE TABLE arkham_auth.users (id UUID, tenant_id UUID)")
            await db.execute("INSERT INTO arkham_auth.users VALUES (?, ?)", [owner, tenant])
            member = await api.post(case + "/members", json={"user_id": str(owner)})
            assert member.is_success, member.text
            assert (await api.get(case)).json()["member_count"] == 1
            assert (await api.delete(case + "/members/" + str(owner))).is_success
            assert (await api.delete(case + "/documents/" + doc.id)).is_success
            assert (await api.get(case + "/stats")).json()["document_count"] == 0
            assert (await api.post(case + "/documents", json={"document_id": doc.id})).is_success

            set_current_tenant_id(uuid.uuid4())
            assert restarted.active_project_id is None
            assert (await api.get(case)).status_code == 404
            assert (await api.put("active", json={"project_id": case})).status_code == 404
            with pytest.raises(DocumentError):
                await frame.documents.create_document("other.txt", b"sample", project_id=case)

            set_current_tenant_id(tenant)
            assert (await api.post(case + "/archive")).is_success
            assert restarted.active_project_id is None
            assert (await api.get("options")).json()["total"] == 0
            assert (await api.put("active", json={"project_id": case})).status_code == 404
            assert (await api.post(case + "/restore")).is_success
            assert (await api.delete(case)).is_success
            assert (await frame.documents.get_document(doc.id)).project_id is None

            # Existing ownerless cases require an explicit recovery decision.
            from pathlib import Path
            from sqlalchemy.exc import DBAPIError

            await db.execute("CREATE TABLE arkham_auth.tenants (id UUID, is_active BOOLEAN)")
            await db.execute("INSERT INTO arkham_auth.tenants VALUES (?, true)", [tenant])
            await db.execute("INSERT INTO arkham_frame.projects (id, name) VALUES (?, 'Legacy')", [case])
            assert (await api.get(case)).status_code == 404
            script = Path(__file__).resolve().parents[3] / "scripts/recover_project_owner.sql"
            sql = script.read_text(encoding="utf8")
            block = sql[sql.index("DO $recover$"):sql.index("COMMIT;")]

            def recover():
                with db._engine.begin() as conn:
                    conn.execute(text("SELECT set_config('arkham.recovery_tenant', :v, true)"),
                                 {"v": str(tenant)})
                    conn.execute(text("SELECT set_config('arkham.recovery_id', :v, true)"),
                                 {"v": case})
                    conn.execute(text(block))

            await db.execute("UPDATE arkham_frame.documents SET project_id=?, tenant_id=? WHERE id=?",
                             [case, uuid.uuid4(), doc.id])
            with pytest.raises(DBAPIError, match="document ownership"):
                recover()
            assert (await api.get(case)).status_code == 404
            await db.execute("UPDATE arkham_frame.documents SET tenant_id=? WHERE id=?", [tenant, doc.id])
            recover()
            assert (await api.get(case)).json()["document_count"] == 1
            assert restarted.active_project_id is None
    finally:
        set_current_tenant_id(previous_tenant)
        await db.shutdown()
