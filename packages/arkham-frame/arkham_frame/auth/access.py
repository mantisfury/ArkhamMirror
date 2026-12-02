"""Application-wide access boundary for built-in, newly installed and reloaded routes."""

from fastapi import Depends, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from .dependencies import (
    check_active_tenant,
    check_single_organization_owner,
    current_optional_user,
    get_async_session,
    require_tenant_user,
)
from .models import Installation, User, UserRole
from . import team
from ..middleware.tenant import get_current_tenant_id, set_current_tenant_id


_TENANT_SHARDS = frozenset({
    "arkham_shard_letters.api", "arkham_shard_packets.api",
    "arkham_shard_reports.api", "arkham_shard_templates.api",
})

_ACCOUNT_HANDLERS = frozenset({
    "get_current_user", "get_current_tenant", "update_current_user",
    "list_tenants", "create_tenant", "list_tenant_users", "create_tenant_user",
    "update_tenant_user", "delete_tenant_user", "list_audit_events",
    "audit_statistics", "export_audit", "list_event_types",
})


def has_tenant_guard(dependant) -> bool:
    """Only endpoints carrying the shard's verified guard may serve ordinary members."""
    return any(
        child.call is require_tenant_user or has_tenant_guard(child)
        for child in dependant.dependencies
    )


_TEAM_CONTROL = frozenset({
    team.status, team.enable, team.projects, team.access, team.audit,
    team.assignments, team.supervisors, team.delegations,
})


def is_team_route(request):
    endpoint = request.scope["endpoint"]
    dependant = request.scope["route"].dependant
    if endpoint in _TEAM_CONTROL:
        return has_tenant_guard(dependant)
    if endpoint.__module__ != "arkham_frame.api.team_casework":
        return False
    guard = team.require_team_reader if request.method in {"GET", "HEAD"} else team.require_team_writer
    return any(child.call is guard for child in dependant.dependencies)


async def require_api_access(
    request: Request,
    response: Response,
    user: User | None = Depends(current_optional_user),
    session: AsyncSession = Depends(get_async_session),
):
    # Classify the matched handler. Client-supplied headers and path prefixes never
    # determine whether a newly registered handler inherits public/tenant access.
    endpoint = request.scope["endpoint"]
    module, name = endpoint.__module__, endpoint.__name__
    public = (
        (module == "arkham_frame.api.health" and name in {"root", "health_check"})
        or (module == "arkham_frame.auth.router" and name in {"check_setup_required", "initial_setup"})
        or (module == "fastapi_users.router.auth" and name == "login")
    )
    if public:
        yield
        return
    if user is None:
        raise HTTPException(status_code=401, detail="Authentication required", headers={"WWW-Authenticate": "Bearer"})
    await check_active_tenant(user, session)

    scoped_shard = module in _TENANT_SHARDS and has_tenant_guard(request.scope["route"].dependant)
    if scoped_shard and request.method not in {"GET", "HEAD"} and not UserRole.has_permission(user.role, "write"):
        raise HTTPException(status_code=403, detail="Analyst role required")

    tenant_route = (
        scoped_shard
        or (module == "arkham_frame.auth.router" and name in _ACCOUNT_HANDLERS)
        or (module == "fastapi_users.router.auth" and name == "logout")
        or (module == "fastapi_users.router.users" and name in {"me", "update_me"})
        or (module == "arkham_frame.api.shards" and name in {"list_shards", "get_shard"})
    )
    installation = await session.get(Installation, 1)
    if installation is None:
        raise HTTPException(status_code=503, detail="Installation state is unavailable")
    if (installation.team_enabled and module == "fastapi_users.router.users"
            and name not in {"me", "update_me"} and request.method not in {"GET", "HEAD"}):
        raise HTTPException(status_code=403, detail="Use the owner account management page")
    team_route = is_team_route(request)
    if team_route:
        response.headers["Cache-Control"] = "private, no-store"
        if user.role == UserRole.VIEWER and request.method not in {"GET", "HEAD"}:
            raise HTTPException(status_code=403, detail="Viewer access is read-only")
    if installation.team_enabled and not (user.is_superuser and user.role == UserRole.ADMIN):
        self_service = (
            (module == "arkham_frame.auth.router" and name in {"get_current_user", "get_current_tenant"})
            or (module == "fastapi_users.router.auth" and name == "logout")
            or (module == "fastapi_users.router.users" and name in {"me", "update_me"})
        )
        if not (team_route or self_service):
            raise HTTPException(status_code=403, detail="Use the project team workspace")
    if not (tenant_route or team_route):
        await check_single_organization_owner(user, session)

    previous = get_current_tenant_id()
    set_current_tenant_id(user.tenant_id)
    request.state.user = user
    try:
        yield
    finally:
        set_current_tenant_id(previous)
