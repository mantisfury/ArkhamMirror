"""Application-wide access boundary for built-in, newly installed and reloaded routes."""

from fastapi import Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from .dependencies import (
    check_active_tenant,
    check_single_organization_owner,
    current_optional_user,
    get_async_session,
    require_tenant_user,
)
from .models import User, UserRole
from ..middleware.tenant import get_current_tenant_id, set_current_tenant_id


_TENANT_SHARDS = frozenset({
    "arkham_shard_letters.api", "arkham_shard_packets.api",
    "arkham_shard_reports.api", "arkham_shard_templates.api",
})

_ACCOUNT_HANDLERS = frozenset({
    "get_current_user", "get_current_tenant", "update_current_user", "session_activity",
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


async def require_api_access(
    request: Request,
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

    # Mutations by ID must go through the organization router, where owner
    # protections, audit logging and organization boundaries are enforced.
    if (module == "fastapi_users.router.users" and name != "update_me"
            and request.method not in {"GET", "HEAD"}):
        raise HTTPException(status_code=403, detail="Use the organization user management page")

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
    if not tenant_route:
        await check_single_organization_owner(user, session)

    previous = get_current_tenant_id()
    set_current_tenant_id(user.tenant_id)
    request.state.user = user
    try:
        yield
    finally:
        set_current_tenant_id(previous)
