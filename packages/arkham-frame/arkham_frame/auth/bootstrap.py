"""Issue a fresh first-install token from the operator's local command line."""

import asyncio
import secrets

from sqlalchemy import select

from .dependencies import async_session_maker, create_db_and_tables, engine
from .models import Installation, Tenant
from .manager import token_digest


async def issue_token() -> str:
    await create_db_and_tables()
    async with async_session_maker.begin() as session:
        installation = await session.get(Installation, 1, with_for_update=True)
        if installation.claimed or await session.scalar(select(Tenant.id).limit(1)):
            raise ValueError("Initial setup is already complete.")
        token = secrets.token_urlsafe(32)
        installation.token_digest = token_digest(token)
    return token


async def main():
    try:
        print(await issue_token())
    except ValueError as error:
        raise SystemExit(str(error)) from None
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
