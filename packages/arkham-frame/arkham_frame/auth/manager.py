"""User manager for FastAPI-Users."""

import os
import hashlib
import secrets
import uuid
from datetime import datetime
from typing import Optional

from fastapi import HTTPException, Request
from fastapi_users import BaseUserManager, UUIDIDMixin
import logging

from .models import Tenant, User

logger = logging.getLogger(__name__)

def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _signing_secret() -> str:
    configured = os.environ.get("AUTH_SECRET_KEY")
    if configured and configured.strip() not in {
        "", "CHANGE-ME-IN-PRODUCTION", "CHANGE-ME-generate-a-secure-random-key",
        "generate-with-openssl-rand-hex-32", "your-secure-random-key",
    }:
        return configured
    logger.warning(
        "Using a temporary authentication secret. Set AUTH_SECRET_KEY to a unique "
        "random value to keep sessions across restarts or share them between workers."
    )
    return secrets.token_urlsafe(48)


SECRET_KEY = _signing_secret()


class UserManager(UUIDIDMixin, BaseUserManager[User, uuid.UUID]):
    """Custom user manager with tenant awareness."""

    reset_password_token_secret = SECRET_KEY
    verification_token_secret = SECRET_KEY

    async def authenticate(self, credentials):
        user = await super().authenticate(credentials)
        if user is None:
            return None
        tenant = await self.user_db.session.get(Tenant, user.tenant_id)
        return user if tenant is not None and tenant.is_active else None

    def confirm_current_password(self, user, current):
        if not current or not self.password_helper.verify_and_update(
            current.get_secret_value(), user.hashed_password
        )[0]:
            raise HTTPException(403, "Current password required")

    async def update(self, user_update, user, safe=False, request=None):
        if user_update.password is not None or user_update.email is not None:
            self.confirm_current_password(user, user_update.current_password)
        return await super().update(user_update, user, safe=safe, request=request)

    async def on_after_register(self, user: User, request: Optional[Request] = None):
        """Called after a user registers."""
        logger.info(f"User {user.email} registered for tenant {user.tenant_id}")

    async def on_after_login(
        self,
        user: User,
        request: Optional[Request] = None,
        response=None,
    ):
        """Called after a user logs in."""
        # Update last_login timestamp
        user.last_login = datetime.utcnow()
        logger.info(f"User {user.email} logged in")

    async def on_after_forgot_password(
        self,
        user: User,
        token: str,
        request: Optional[Request] = None,
    ):
        """Called after password reset token is generated."""
        logger.info(f"Password reset requested for {user.email}")
        # In production, send email with token

    async def on_after_reset_password(
        self,
        user: User,
        request: Optional[Request] = None,
    ):
        """Called after password is reset."""
        logger.info(f"Password reset completed for {user.email}")

    async def on_after_request_verify(
        self,
        user: User,
        token: str,
        request: Optional[Request] = None,
    ):
        """Called after verification token is generated."""
        logger.info(f"Verification requested for {user.email}")
        # In production, send verification email

    async def on_after_verify(
        self,
        user: User,
        request: Optional[Request] = None,
    ):
        """Called after user is verified."""
        logger.info(f"User {user.email} verified")
