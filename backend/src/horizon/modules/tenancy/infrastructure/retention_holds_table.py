"""`tenancy.retention_holds` (migration c5a8e1f4d729): the tenants whose runs and plans retention does not delete."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import Column, DateTime, MetaData, Table, Text, Uuid, delete
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

retention_holds = Table(
    "retention_holds",
    MetaData(schema="tenancy"),
    Column("tenant_id", Uuid, primary_key=True),
    Column("reference", Text, nullable=False),
    Column("held_at", DateTime(timezone=True), nullable=False),
)


async def insert_hold(connection: AsyncConnection, tenant_id: UUID, reference: str) -> bool:
    """Whether this made the hold; a tenant that has one keeps it as it is."""
    statement = insert(retention_holds).values(tenant_id=tenant_id, reference=reference)
    return (await connection.execute(statement.on_conflict_do_nothing())).rowcount == 1


async def delete_hold(connection: AsyncConnection) -> str | None:
    """The reference of the hold that ended; None when the tenant had none."""
    ended: str | None = (
        await connection.execute(delete(retention_holds).returning(retention_holds.c.reference))
    ).scalar()
    return ended
