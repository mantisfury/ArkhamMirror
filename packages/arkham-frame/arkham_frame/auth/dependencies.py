"""Authentication dependencies."""

import os
import uuid
from typing import AsyncGenerator, Optional

from fastapi import Depends, HTTPException, status
from fastapi_users import FastAPIUsers
from fastapi_users.jwt import decode_jwt, generate_jwt
from jwt import PyJWTError
from fastapi_users.authentication import (
    AuthenticationBackend,
    BearerTransport,
    JWTStrategy,
)
from fastapi_users.db import SQLAlchemyUserDatabase
from sqlalchemy import exists, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker

from ..database_url import database_url
from .models import User, UserRole, Base, Tenant, Installation
from ..middleware.tenant import get_current_tenant_id, set_current_tenant_id
from .manager import SECRET_KEY, UserManager

# Configuration from environment
JWT_LIFETIME = int(os.environ.get("JWT_LIFETIME_SECONDS", "3600"))
DATABASE_URL = os.environ.get(
    "AUTH_DATABASE_URL",
    database_url("postgresql+asyncpg://arkham@localhost/arkhamdb")
)

# Ensure async driver
if DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+asyncpg://", 1)

# Async engine and session
engine = create_async_engine(DATABASE_URL, echo=False)
async_session_maker = async_sessionmaker(engine, expire_on_commit=False)


async def create_db_and_tables():
    """Create auth database tables."""
    async with engine.begin() as conn:
        # Create schema if not exists
        await conn.execute(text("CREATE SCHEMA IF NOT EXISTS arkham_auth"))
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(text("""
            ALTER TABLE arkham_auth.installation
            ADD COLUMN IF NOT EXISTS team_enabled BOOLEAN NOT NULL DEFAULT FALSE
        """))
        await conn.execute(text("""
            ALTER TABLE arkham_auth.users
            ADD COLUMN IF NOT EXISTS session_revision INTEGER NOT NULL DEFAULT 0
        """))
        # Existing installations retain their owner and never re-enter bootstrap.
        # An already-shared database cannot be treated as a single tenant later.
        await conn.execute(text("""
            INSERT INTO arkham_auth.installation (id, claimed, legacy_tenant_id)
            SELECT 1, COUNT(*) > 0,
                   CASE WHEN COUNT(*) = 1 THEN (array_agg(id))[1] END
              FROM arkham_auth.tenants
            ON CONFLICT (id) DO NOTHING
        """))


async def get_async_session() -> AsyncGenerator[AsyncSession, None]:
    """Get async database session."""
    async with async_session_maker() as session:
        yield session


async def get_user_db(session: AsyncSession = Depends(get_async_session)):
    """Get user database adapter."""
    yield SQLAlchemyUserDatabase(session, User)


async def get_user_manager(user_db=Depends(get_user_db)):
    """Get user manager instance."""
    yield UserManager(user_db)


class AccountStrategy(JWTStrategy):
    """Require a fresh login after a team account's access or password changes."""

    async def write_token(self, user):
        claims = {"sub": str(user.id), "aud": self.token_audience, "rev": user.session_revision}
        return generate_jwt(claims, self.encode_key, self.lifetime_seconds, algorithm=self.algorithm)

    async def read_token(self, token, user_manager):
        user = await super().read_token(token, user_manager)
        if user is None:
            return None
        try:
            claims = decode_jwt(token, self.decode_key, self.token_audience, algorithms=[self.algorithm])
        except PyJWTError:
            return None
        # Existing logins issued before this migration belong to revision zero.
        return user if claims.get("rev", 0) == user.session_revision else None


def get_jwt_strategy() -> JWTStrategy:
    """Create JWT strategy."""
    return AccountStrategy(secret=SECRET_KEY, lifetime_seconds=JWT_LIFETIME)


# Transport and backend
bearer_transport = BearerTransport(tokenUrl="api/auth/jwt/login")

auth_backend = AuthenticationBackend(
    name="jwt",
    transport=bearer_transport,
    get_strategy=get_jwt_strategy,
)

# FastAPI Users instance
fastapi_users = FastAPIUsers[User, uuid.UUID](get_user_manager, [auth_backend])

# Dependency shortcuts
current_active_user = fastapi_users.current_user(active=True)
current_superuser = fastapi_users.current_user(active=True, superuser=True)
current_optional_user = fastapi_users.current_user(active=True, optional=True)


async def check_active_tenant(user: User, session: AsyncSession) -> None:
    tenant = await session.get(Tenant, user.tenant_id) if user.tenant_id else None
    if tenant is None or not tenant.is_active or not UserRole.has_permission(user.role, "read"):
        raise HTTPException(status_code=403, detail="Active tenant access required")


async def require_tenant_user(
    user: User = Depends(current_active_user),
    session: AsyncSession = Depends(get_async_session),
) -> AsyncGenerator[User, None]:
    """Bind shard queries to the active tenant of the authenticated user."""
    await check_active_tenant(user, session)

    previous = get_current_tenant_id()
    set_current_tenant_id(user.tenant_id)
    try:
        yield user
    finally:
        set_current_tenant_id(previous)


async def require_installation_owner(user: User = Depends(require_tenant_user)) -> User:
    if not user.is_superuser:
        raise HTTPException(status_code=403, detail="Installation owner required")
    return user


async def can_access_local_workspace(user: User, session: AsyncSession) -> bool:
    if not user.is_superuser:
        return False
    other_organizations = exists().where(Tenant.id != user.tenant_id)
    eligible = await session.scalar(select(Installation.id).where(
        Installation.id == 1,
        Installation.claimed.is_(True),
        Installation.legacy_tenant_id == user.tenant_id,
        ~other_organizations,
    ))
    return bool(eligible)


async def check_single_organization_owner(user: User, session: AsyncSession) -> None:
    if not user.is_superuser:
        raise HTTPException(status_code=403, detail="Installation owner required")
    if not await can_access_local_workspace(user, session):
        raise HTTPException(status_code=403, detail="This feature requires a single-organization installation")


async def require_local_installation_owner(
    user: User = Depends(require_installation_owner),
    session: AsyncSession = Depends(get_async_session),
) -> User:
    await check_single_organization_owner(user, session)
    return user


def require_role(required_role: str):
    """
    Dependency factory for role-based access control.

    Usage:
        @router.get("/admin-only")
        async def admin_endpoint(user: User = Depends(require_role("admin"))):
            ...
    """
    async def check_role(user: User = Depends(require_tenant_user)) -> User:
        hierarchy = UserRole.get_hierarchy()
        user_level = hierarchy.get(user.role, -1)
        required_level = hierarchy[required_role]

        if user_level < required_level:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Role '{required_role}' required"
            )
        return user

    return check_role


def require_permission(permission: str):
    """
    Dependency factory for permission-based access control.

    Usage:
        @router.post("/documents")
        async def create_doc(user: User = Depends(require_permission("write"))):
            ...
    """
    async def check_permission(user: User = Depends(require_tenant_user)) -> User:
        if not UserRole.has_permission(user.role, permission):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Permission '{permission}' required"
            )
        return user

    return check_permission


# Pre-built role requirements
require_admin = require_role(UserRole.ADMIN)
require_analyst = require_role(UserRole.ANALYST)

# Pre-built permission requirements
require_write = require_permission("write")
require_delete = require_permission("delete")
require_manage_users = require_permission("manage_users")
