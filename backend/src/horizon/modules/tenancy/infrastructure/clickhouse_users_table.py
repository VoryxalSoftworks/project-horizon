"""`tenancy.clickhouse_users` (migration 20261230_1700_clickhouse_users): `worker_rt` writes a tenant's row and
`provision_rt` reads it, each for the bound tenant."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection


async def mark_users_made(connection: AsyncConnection, tenant_id: UUID) -> None:
    await connection.execute(
        text("INSERT INTO tenancy.clickhouse_users (tenant_id) VALUES (:tenant) ON CONFLICT (tenant_id) DO NOTHING"),
        {"tenant": tenant_id},
    )


async def users_were_made(connection: AsyncConnection, tenant_id: UUID) -> bool:
    found = await connection.execute(
        text("SELECT EXISTS (SELECT tenant_id FROM tenancy.clickhouse_users WHERE tenant_id = :tenant)"),
        {"tenant": tenant_id},
    )
    return bool(found.scalar_one())
