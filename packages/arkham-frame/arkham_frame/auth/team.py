"""Explicit delegation for the original single organization.

Decisions use live records. Session tokens and legacy project member labels
carry no project rights. The installation row serializes grant mutations
with team writes. User and project locks cover changes by the owner.
"""
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, SecretStr, StrictBool
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from . import team_schema
from .dependencies import get_async_session, get_user_manager, require_tenant_user
from .models import User


router = APIRouter(prefix="/api/team", tags=["Team"])
Session = Depends(get_async_session)
Member = Depends(require_tenant_user)


def _status(conn, user, *, lock=False):
    sql = """SELECT i.team_enabled AS enabled, u.role,
                    u.is_superuser AND u.role='admin' AS owner,
                    i.claimed AND coalesce(i.legacy_tenant_id=t.id, false)
                        AND NOT EXISTS (SELECT 1 FROM arkham_auth.tenants WHERE id<>t.id) AS eligible
             FROM arkham_auth.installation i
             CROSS JOIN arkham_auth.users u JOIN arkham_auth.tenants t ON t.id=u.tenant_id
             WHERE i.id=1 AND u.id=:id AND t.id=:tenant AND t.is_active AND u.is_active
               AND u.session_revision=:revision"""
    if lock:
        sql += " FOR UPDATE OF i FOR SHARE OF u, t"
    row = conn.execute(text(sql), {
        "id": user.id, "tenant": user.tenant_id, "revision": user.session_revision
    }).mappings().one_or_none()
    if row is None or row["role"] not in {"admin", "analyst", "viewer"}:
        raise HTTPException(403, "Active account required")
    return dict(row, can_enable=row["owner"] and row["eligible"] and not row["enabled"])


def _role(conn, user, *, write=False, admin=False, lock=False):
    state = _status(conn, user, lock=lock)
    if not (state["enabled"] and state["eligible"]):
        raise HTTPException(403, "Team workspace unavailable")
    role = state["role"]
    if (write and role == "viewer") or (admin and role != "admin"):
        raise HTTPException(403, "Insufficient team permissions")
    return role


def audit_team(conn, user, action, project_id=None, subject_id=None):
    conn.execute(text("""
        INSERT INTO arkham_auth.team_audit (tenant_id,actor_id,action,project_id,subject_id)
        VALUES (:tenant,:id,:action,:project,:subject)
    """), {"tenant": user.tenant_id, "id": user.id, "action": action, "project": project_id,
           "subject": str(subject_id) if subject_id is not None else None})


# Shared by the project picker and detail routes. No unassigned or legacy
# tenant-less projects, even for admins. Restrict delegation to live analysts.
_VISIBLE = """
    FROM arkham_frame.projects p
    JOIN arkham_auth.users me ON me.id=:id AND me.tenant_id=p.tenant_id AND me.is_active
    WHERE p.tenant_id=:tenant AND coalesce(p.settings->>'status','active')='active'
      AND (me.role='admin'
        OR (me.role='analyst' AND EXISTS (
              SELECT 1 FROM arkham_auth.team_assignments a
              WHERE a.analyst_id=me.id AND a.project_id=p.id))
        OR (me.role='viewer' AND EXISTS (
              SELECT 1 FROM arkham_auth.team_delegations d
              JOIN arkham_auth.users leader ON leader.id=d.analyst_id
              WHERE d.viewer_id=me.id AND d.project_id=p.id
                AND leader.role='analyst' AND leader.is_active AND leader.tenant_id=p.tenant_id)))
"""


def _project(conn, user, project_id, *, lock=False):
    sql = "SELECT p.id " + _VISIBLE + " AND p.id=:project"
    if lock:
        sql += " FOR SHARE OF p"
    match = conn.execute(text(sql), {
        "tenant": user.tenant_id, "id": user.id, "project": project_id
    }).scalar_one_or_none()
    if match is None:
        raise HTTPException(404, "Project unavailable")


def check_team_project(conn, user, project_id, *, write=False):
    _role(conn, user, write=write, lock=write)
    _project(conn, user, project_id, lock=write)


async def _run(session, func, *args, **kwargs):
    return await session.run_sync(lambda db: func(db.connection(), *args, **kwargs))


async def require_team_reader(project_id: str, user: User = Member, session: AsyncSession = Session):
    await _run(session, check_team_project, user, project_id)
    return user


async def require_team_writer(project_id: str, user: User = Member, session: AsyncSession = Session):
    # Early check only. Each mutation must repeat it with write=True inside
    # the transaction persisting data. Do not take locks across connections.
    await _run(session, _role, user, write=True)
    await _run(session, _project, user, project_id)
    return user


@router.get("/status")
async def status(user: User = Member, session: AsyncSession = Session):
    return await _run(session, _status, user)


class Activation(BaseModel):
    confirm: StrictBool
    current_password: SecretStr | None = Field(default=None, exclude=True)


def _enable(conn, user):
    from ..api import team_casework

    state = _status(conn, user, lock=True)
    if not state["owner"] or not state["eligible"]:
        raise HTTPException(403, "Original single-organization owner required")
    if state["enabled"]:
        return state
    team_schema.create_schema(conn)
    team_casework.create_schema(conn)
    conn.execute(text("UPDATE arkham_auth.installation SET team_enabled=TRUE WHERE id=1"))
    conn.execute(text("""
        UPDATE arkham_auth.users SET session_revision=session_revision+1
        WHERE tenant_id=:org AND id<>:owner
    """), {"org": user.tenant_id, "owner": user.id})
    audit_team(conn, user, "team.enabled")
    return dict(state, enabled=True, can_enable=False)


@router.post("/enable")
async def enable(payload: Activation, user: User = Member, session: AsyncSession = Session,
                 manager=Depends(get_user_manager)):
    if not payload.confirm:
        raise HTTPException(400, "Explicit confirmation required")
    if not user.is_superuser or user.role != "admin":
        raise HTTPException(403, "Original single-organization owner required")
    manager.confirm_current_password(user, payload.current_password)
    # _enable rechecks the owner and account revision under lock. A password
    # change since confirmation prevents this permanent migration.
    result = await _run(session, _enable, user)
    await session.commit()
    return result


def _projects(conn, user):
    _role(conn, user)
    return {"items": [dict(r) for r in conn.execute(
        text("SELECT p.id,p.name " + _VISIBLE + " ORDER BY p.name,p.id"),
        {"id": user.id, "tenant": user.tenant_id}
    ).mappings()]}


@router.get("/projects")
async def projects(user: User = Member, session: AsyncSession = Session):
    return await _run(session, _projects, user)


def _access(conn, user):
    admin = _role(conn, user, write=True) == "admin"
    args = {"tenant": user.tenant_id, "id": user.id, "admin": admin}
    result = {"users": [dict(r) for r in conn.execute(text("""
        SELECT id,email,role,display_name FROM arkham_auth.users
        WHERE tenant_id=:tenant AND is_active
          AND (:admin OR id=:id OR id IN (
              SELECT viewer_id FROM arkham_auth.team_supervisors WHERE analyst_id=:id))
        ORDER BY email
    """), args).mappings()]}
    for table in ("assignments", "supervisors", "delegations"):
        sql = f"""SELECT g.* FROM arkham_auth.team_{table} g
                  JOIN arkham_auth.users u ON u.id=g.analyst_id
                  WHERE u.tenant_id=:tenant AND (:admin OR u.id=:id)"""
        result[table] = [dict(r) for r in conn.execute(text(sql), args).mappings()]
    return result


@router.get("/access")
async def access(user: User = Member, session: AsyncSession = Session):
    return await _run(session, _access, user)


def _audit(conn, user):
    _role(conn, user, admin=True)
    return {"items": [dict(r) for r in conn.execute(text("""
        SELECT timestamp,actor_id,action,project_id,subject_id FROM arkham_auth.team_audit
        WHERE tenant_id=:tenant ORDER BY id DESC LIMIT 100
    """), {"tenant": user.tenant_id}).mappings()]}


@router.get("/audit")
async def audit(user: User = Member, session: AsyncSession = Session):
    return await _run(session, _audit, user)


def _target(conn, user, target, role):
    allowed = conn.execute(text("""
        SELECT id FROM arkham_auth.users
        WHERE id=:id AND role=:role AND tenant_id=:tenant AND is_active AND NOT is_superuser
        FOR SHARE
    """), {"id": target, "role": role, "tenant": user.tenant_id}).scalar_one_or_none()
    if allowed is None:
        raise HTTPException(404, "Account unavailable")


def _grant(conn, user, kind, adding, analyst_id, viewer_id=None, project_id=None):
    role = _role(conn, user, write=True, lock=True, admin=kind != "delegation")
    if kind == "delegation":
        own_team = role == "analyst" and user.id == analyst_id
        if not own_team and not (role == "admin" and not adding):
            raise HTTPException(403, "Only the assigned analyst can share with their viewers")
    _target(conn, user, analyst_id, "analyst")
    if project_id is not None:
        _project(conn, user, project_id, lock=True)
    if viewer_id is not None:
        _target(conn, user, viewer_id, "viewer")
    args = {"analyst_id": analyst_id, "project_id": project_id, "viewer_id": viewer_id}
    if viewer_id is not None:
        supervisor = conn.execute(text("""
            SELECT analyst_id FROM arkham_auth.team_supervisors WHERE viewer_id=:viewer_id
        """), args).scalar_one_or_none()
        if kind == "supervisor" and adding and supervisor not in (None, analyst_id):
            raise HTTPException(409, "Remove the existing supervisor first")
        if kind == "delegation" and supervisor != analyst_id:
            raise HTTPException(404, "Viewer unavailable")

    # Only these internal constants enter the statement. Bind all identifiers
    # supplied by the caller as data, including case IDs.
    table, fields = {
        "assignment": ("team_assignments", ("analyst_id", "project_id")),
        "supervisor": ("team_supervisors", ("analyst_id", "viewer_id")),
        "delegation": ("team_delegations", ("analyst_id", "project_id", "viewer_id")),
    }[kind]
    if adding:
        columns = ", ".join(fields)
        values = ", ".join(":" + key for key in fields)
        sql = f"INSERT INTO arkham_auth.{table} ({columns}) VALUES ({values}) ON CONFLICT DO NOTHING"
    else:
        where = " AND ".join(f"{key}=:{key}" for key in fields)
        sql = f"DELETE FROM arkham_auth.{table} WHERE {where}"
    changed = conn.execute(text(sql + " RETURNING analyst_id"), args).first()
    if changed:
        subject = str(analyst_id) + ("/" + str(viewer_id) if viewer_id else "")
        audit_team(conn, user, kind + (".granted" if adding else ".revoked"), project_id, subject)


@router.post("/assignments/{analyst_id}/{project_id}")
@router.delete("/assignments/{analyst_id}/{project_id}")
async def assignments(request: Request, analyst_id: UUID, project_id: str,
                      user: User = Member, session: AsyncSession = Session):
    await _run(session, _grant, user, "assignment", request.method == "POST",
               analyst_id, project_id=project_id)
    await session.commit()
    return {"ok": True}


@router.post("/supervisors/{analyst_id}/{viewer_id}")
@router.delete("/supervisors/{analyst_id}/{viewer_id}")
async def supervisors(request: Request, analyst_id: UUID, viewer_id: UUID,
                      user: User = Member, session: AsyncSession = Session):
    await _run(session, _grant, user, "supervisor", request.method == "POST", analyst_id, viewer_id)
    await session.commit()
    return {"ok": True}


@router.post("/delegations/{analyst_id}/{viewer_id}/{project_id}")
@router.delete("/delegations/{analyst_id}/{viewer_id}/{project_id}")
async def delegations(request: Request, analyst_id: UUID, viewer_id: UUID, project_id: str,
                      user: User = Member, session: AsyncSession = Session):
    await _run(session, _grant, user, "delegation", request.method == "POST",
               analyst_id, viewer_id, project_id)
    await session.commit()
    return {"ok": True}
