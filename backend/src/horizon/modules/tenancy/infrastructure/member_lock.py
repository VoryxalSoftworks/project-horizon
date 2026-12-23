"""A lock on one user, or on one address before it has a user, held until the transaction ends."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection


async def lock_user(connection: AsyncConnection, user_id: UUID, *, idle_seconds: int) -> None:
    """Wait for, then hold, the lock on `user_id`: changes to one user's roles run one at a time. The wait is a
    statement like any other, so the connection's `statement_timeout` ends it with an error, before any change.
    The transaction may then sit idle for `idle_seconds` before the server ends it, and the lock with it."""
    await _lock(connection, f"tenancy.user_roles:{user_id}", idle_seconds)


async def lock_email(connection: AsyncConnection, email: str, *, idle_seconds: int) -> None:
    """As `lock_user`, for an address: two tenants inviting it at once do so one after the other."""
    await _lock(connection, f"tenancy.invited:{email}", idle_seconds)


async def _lock(connection: AsyncConnection, key: str, idle_seconds: int) -> None:
    await connection.execute(
        text("SELECT set_config('idle_in_transaction_session_timeout', :idle, true)"), {"idle": f"{idle_seconds}s"}
    )
    await connection.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})
