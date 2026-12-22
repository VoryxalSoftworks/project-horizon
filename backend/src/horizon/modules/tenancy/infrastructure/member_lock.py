"""A lock on one user, held until the transaction ends."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection


async def lock_user(connection: AsyncConnection, user_id: UUID) -> None:
    """Wait for, then hold, the lock on `user_id`: changes to one user's roles run one at a time."""
    await connection.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": f"tenancy.user_roles:{user_id}"}
    )
