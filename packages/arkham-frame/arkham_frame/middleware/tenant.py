"""Tenant context for multi-tenancy."""

import contextvars
from typing import Optional
from uuid import UUID

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

# Context variable to store current tenant ID
_current_tenant_id: contextvars.ContextVar[Optional[UUID]] = contextvars.ContextVar(
    "current_tenant_id", default=None
)


# Only a view preference. ProjectService checks it against the tenant supplied
# by require_api_access; it cannot select an organization or grant access.
browser_project: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "browser_project", default=None
)


def get_current_tenant_id() -> Optional[UUID]:
    """Get the current tenant ID from context."""
    return _current_tenant_id.get()


def set_current_tenant_id(tenant_id: Optional[UUID]) -> None:
    """Set the current tenant ID in context."""
    _current_tenant_id.set(tenant_id)


class TenantContextMiddleware(BaseHTTPMiddleware):
    """Extract tenant from authenticated user and set in context.

    This middleware runs after authentication and extracts the tenant_id
    from the authenticated user, making it available via get_current_tenant_id()
    for tenant-scoped database queries.
    """

    async def dispatch(self, request: Request, call_next):
        # A first-party ASGI call may be nested inside another authenticated
        # request. Each call starts with its own state; the parent resumes with
        # its original tenant on success, error, or cancellation.
        user = getattr(request.state, "user", None)
        selection = request.headers.get("X-Arkham-Project")
        token = _current_tenant_id.set(getattr(user, "tenant_id", None))
        project = browser_project.set(selection)
        try:
            return await call_next(request)
        finally:
            browser_project.reset(project)
            _current_tenant_id.reset(token)
