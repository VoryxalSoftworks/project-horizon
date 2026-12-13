"""A lock on one member of a tenant, held until the transaction ends."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.tenancy import TenantContext


async def lock_member(connection: AsyncConnection, context: TenantContext, user_id: UUID) -> None:
    """Wait for, then hold, the lock on `user_id` in the tenant: changes to one member run one at a time."""
    await connection.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"identity.member:{context.tenant_id}:{user_id}"},
    )
