"""Exercise delegation and revocation in isolated PostgreSQL databases."""
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import create_async_engine

from arkham_frame.auth import dependencies, team


@pytest_asyncio.fixture
async def group(worker_database_url, release_db_url, monkeypatch):
    auth_engine = create_async_engine(release_db_url)
    try:
        monkeypatch.setattr(dependencies, "engine", auth_engine)
        await dependencies.create_db_and_tables()
    finally:
        await auth_engine.dispose()
    engine = create_engine(worker_database_url)
    try:
        with engine.begin() as db:
            org = uuid4()
            db.execute(text("CREATE SCHEMA arkham_frame"))
            db.execute(text("CREATE TABLE arkham_frame.documents (id text PRIMARY KEY)"))
            db.execute(text("""CREATE TABLE arkham_frame.projects (
                id text PRIMARY KEY, name text, tenant_id uuid, settings jsonb)"""))
            db.execute(text("""INSERT INTO arkham_auth.tenants (id,name,slug,is_active)
                               VALUES (:org,'test','test',true)"""), {"org": org})
            db.execute(text("""UPDATE arkham_auth.installation SET claimed=true, legacy_tenant_id=:org
                               WHERE id=1"""), {"org": org})
            db.execute(text("""INSERT INTO arkham_frame.projects VALUES
                    ('A','A',:org,NULL), ('B','B',:org,NULL), ('C','unknown',NULL,NULL)"""), {"org": org})
            members = []
            for i, role in enumerate(("admin", "admin", "analyst", "analyst", "viewer")):
                user = SimpleNamespace(id=uuid4(), tenant_id=org, session_revision=0)
                db.execute(text("""INSERT INTO arkham_auth.users
                        (id,tenant_id,email,hashed_password,is_active,is_superuser,is_verified,role)
                        VALUES (:id,:tenant_id,:email,'',true,:owner,true,:role)"""),
                           dict(vars(user), role=role, email=f"user{i}@example.org", owner=i == 0))
                members.append(user)
            yield (db, *members)
    finally:
        engine.dispose()


def rejected(code, fn, *args, **kwargs):
    with pytest.raises(HTTPException) as exc:
        fn(*args, **kwargs)
    assert exc.value.status_code == code


def test_project_grants_and_supervision(group):
    db, owner, admin, lead, other, viewer = group
    rejected(403, team._enable, db, admin)
    rejected(403, team._projects, db, viewer)
    assert team._enable(db, owner)["enabled"]
    assert team._enable(db, owner)["enabled"]
    rejected(403, team._projects, db, lead)
    for person in (admin, lead, other, viewer):
        person.session_revision = 1
    assert team._projects(db, lead)["items"] == []
    assert len(team._projects(db, admin)["items"]) == 2
    grant = team._grant
    rejected(403, grant, db, lead, "assignment", True, lead.id, project_id="A")
    rejected(404, grant, db, admin, "assignment", True, viewer.id, project_id="A")
    grant(db, admin, "assignment", True, lead.id, project_id="A")
    grant(db, admin, "assignment", True, other.id, project_id="B")
    grant(db, admin, "supervisor", True, lead.id, viewer.id)
    rejected(409, grant, db, admin, "supervisor", True, other.id, viewer.id)
    rejected(404, grant, db, other, "delegation", True, other.id, viewer.id, "B")
    rejected(403, grant, db, other, "delegation", True, lead.id, viewer.id, "A")
    rejected(404, grant, db, lead, "delegation", True, lead.id, viewer.id, "B")
    grant(db, lead, "delegation", True, lead.id, viewer.id, "A")
    assert team._projects(db, viewer)["items"] == [{"id": "A", "name": "A"}]
    assert {m["id"] for m in team._access(db, lead)["users"]} == {viewer.id, lead.id}
    rejected(403, team._access, db, viewer)
    rejected(403, team._audit, db, lead)
    rejected(404, team.check_team_project, db, viewer, "B")
    rejected(403, team.check_team_project, db, viewer, "A", write=True)
    team.check_team_project(db, lead, "A", write=True)
    grant(db, admin, "assignment", False, lead.id, project_id="A")
    grant(db, admin, "assignment", True, lead.id, project_id="A")
    rejected(404, team.check_team_project, db, viewer, "A")
    grant(db, lead, "delegation", True, lead.id, viewer.id, "A")
    grant(db, admin, "supervisor", False, lead.id, viewer.id)
    grant(db, admin, "supervisor", True, lead.id, viewer.id)
    rejected(404, team.check_team_project, db, viewer, "A")
    assert team._audit(db, owner)["items"][0]["action"] == "supervisor.granted"
    db.execute(text("""INSERT INTO arkham_auth.tenants(id,name,slug,is_active)
                       VALUES (:id,'second','second',true)"""), {"id": uuid4()})
    rejected(403, team._projects, db, admin)


@pytest.mark.parametrize("transition", ["role", "active", "archive", "delete"])
def test_old_rights_never_return(group, transition):
    db, owner, admin, lead, _, viewer = group
    team._enable(db, owner)
    for person in (admin, lead, viewer):
        person.session_revision = 1
    team._grant(db, admin, "assignment", True, lead.id, project_id="A")
    team._grant(db, admin, "supervisor", True, lead.id, viewer.id)
    team._grant(db, lead, "delegation", True, lead.id, viewer.id, "A")
    changes = {
        "role": ["UPDATE arkham_auth.users SET role='viewer' WHERE id=:lead",
                 "UPDATE arkham_auth.users SET role='analyst' WHERE id=:lead"],
        "active": ["UPDATE arkham_auth.users SET is_active=false WHERE id=:viewer",
                   "UPDATE arkham_auth.users SET is_active=true WHERE id=:viewer"],
        "archive": ["""UPDATE arkham_frame.projects SET settings='{"status":"archived"}'
                       WHERE id='A'""", "UPDATE arkham_frame.projects SET settings=NULL WHERE id='A'"],
        "delete": ["DELETE FROM arkham_frame.projects WHERE id='A'",
                   "INSERT INTO arkham_frame.projects VALUES ('A','new',:org,NULL)"],
    }
    for sql in changes[transition]:
        db.execute(text(sql), dict(lead=lead.id, viewer=viewer.id, org=owner.tenant_id))
    if transition == "active":
        rejected(403, team.check_team_project, db, viewer, "A")
        viewer.session_revision = 3
    assert not team._access(db, admin)["delegations"]
    rejected(404, team.check_team_project, db, viewer, "A")
