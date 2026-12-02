"""Revocable, time-limited local sign-ins.

The signed token supplies the absolute deadline and account revision. A
database row keyed by an independent random ID supplies the idle deadline.
Only explicit user activity renews it. API polling, worker and other data
requests cannot keep an unattended browser signed in.
"""
import uuid

from fastapi import HTTPException
from fastapi_users import exceptions
from fastapi_users.authentication import JWTStrategy
from fastapi_users.jwt import decode_jwt, generate_jwt
from jwt import PyJWTError
from sqlalchemy import text


async def install_sessions(conn):
    for statement in (
        """ALTER TABLE arkham_auth.users
           ADD COLUMN IF NOT EXISTS session_revision INTEGER NOT NULL DEFAULT 0""",
        """CREATE TABLE IF NOT EXISTS arkham_auth.login_sessions (
            id uuid PRIMARY KEY, user_id uuid NOT NULL REFERENCES arkham_auth.users ON DELETE CASCADE,
            idle_until timestamptz NOT NULL DEFAULT (clock_timestamp() + interval '15 minutes')
        )""",
        # Apply this to every update path, including direct administrator changes.
        """CREATE OR REPLACE FUNCTION arkham_auth.invalidate_sessions() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            NEW.session_revision := OLD.session_revision + 1;
            RETURN NEW;
        END $$""",
        """CREATE OR REPLACE TRIGGER invalidate_sessions BEFORE UPDATE ON arkham_auth.users
        FOR EACH ROW WHEN (
            (OLD.role, OLD.is_active, OLD.tenant_id, OLD.is_superuser, OLD.hashed_password, OLD.email)
            IS DISTINCT FROM
            (NEW.role, NEW.is_active, NEW.tenant_id, NEW.is_superuser, NEW.hashed_password, NEW.email)
        ) EXECUTE FUNCTION arkham_auth.invalidate_sessions()""",
        # Disabled organizations are already denied. Old logins must not come
        # back to life if the organization is reactivated.
        """CREATE OR REPLACE FUNCTION arkham_auth.reactivate_organization() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            UPDATE arkham_auth.users SET session_revision=session_revision+1 WHERE tenant_id=NEW.id;
            RETURN NEW;
        END $$""",
        """CREATE OR REPLACE TRIGGER reactivate_organization AFTER UPDATE ON arkham_auth.tenants
        FOR EACH ROW WHEN (NOT OLD.is_active AND NEW.is_active)
        EXECUTE FUNCTION arkham_auth.reactivate_organization()""",
    ):
        await conn.execute(text(statement))


class AccountStrategy(JWTStrategy):
    def __init__(self, session, **settings):
        super().__init__(**settings)
        if not self.lifetime_seconds or self.lifetime_seconds <= 0:
            raise ValueError("A positive JWT_LIFETIME_SECONDS is required")
        self.session = session

    async def write_token(self, user):
        login = uuid.uuid4()
        claims = {"sub": str(user.id), "aud": self.token_audience,
                  "rev": user.session_revision, "jti": str(login)}
        token = generate_jwt(claims, self.encode_key, self.lifetime_seconds, algorithm=self.algorithm)
        await self.session.execute(text("""
            DELETE FROM arkham_auth.login_sessions WHERE idle_until <= clock_timestamp()
        """))
        await self.session.execute(text("""
            INSERT INTO arkham_auth.login_sessions (id,user_id) VALUES (:login,:user)
        """), {"login": login, "user": user.id})
        await self.session.commit()
        return token

    def _claims(self, token):
        claims = decode_jwt(token, self.decode_key, self.token_audience, algorithms=[self.algorithm])
        if not all(key in claims for key in ("sub", "rev", "jti", "exp")):
            raise ValueError("Please sign in again after upgrading.")
        return claims

    async def read_token(self, token, user_manager):
        if not token:
            return None
        try:
            claims = self._claims(token)
            login = uuid.UUID(claims["jti"])
            user = await user_manager.get(user_manager.parse_id(claims["sub"]))
        except (PyJWTError, ValueError, exceptions.UserNotExists, exceptions.InvalidID):
            return None
        if claims["rev"] != user.session_revision:
            return None
        valid = await self.session.scalar(text("""
            SELECT 1 FROM arkham_auth.login_sessions
            WHERE id=:login AND user_id=:user AND idle_until > clock_timestamp()
        """), {"login": login, "user": user.id})
        return user if valid else None

    def _params(self, token, user):
        try:
            return {"login": uuid.UUID(self._claims(token)["jti"]), "user": user.id}
        except (PyJWTError, ValueError):
            raise HTTPException(401, "Please sign in again") from None

    async def record_activity(self, token, user):
        renewed = await self.session.scalar(text("""
            UPDATE arkham_auth.login_sessions
            SET idle_until=clock_timestamp() + interval '15 minutes'
            WHERE id=:login AND user_id=:user AND idle_until > clock_timestamp()
            RETURNING id
        """), self._params(token, user))
        if not renewed:
            raise HTTPException(401, "Please sign in again")
        await self.session.commit()

    async def destroy_token(self, token, user):
        await self.session.execute(text("""
            DELETE FROM arkham_auth.login_sessions WHERE id=:login AND user_id=:user
        """), self._params(token, user))
        await self.session.commit()
