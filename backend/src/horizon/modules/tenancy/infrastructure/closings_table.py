"""`tenancy.closings` (migration 20261225_2100_tenant_closing). Only `offboard_rt` writes it, and only what is here: the
table's triggers write the times and move the tenant's status, so neither can be given."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import Column, DateTime, MetaData, RowMapping, Table, Text, Uuid, func, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.modules.tenancy.domain.closing import Closing

closings = Table(
    "closings",
    MetaData(schema="tenancy"),
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("reference", Text, nullable=False),
    Column("closed_at", DateTime(timezone=True), nullable=False),
    Column("erase_after", DateTime(timezone=True), nullable=False),
    Column("reopened_at", DateTime(timezone=True)),
)


async def lock_closing(connection: AsyncConnection, tenant_id: UUID) -> None:
    """Until the transaction ends, no other command closes or reopens the tenant."""
    key = f"tenancy.closing:{tenant_id}"
    await connection.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})


async def insert_closing(connection: AsyncConnection, tenant_id: UUID, closing_id: UUID, reference: str) -> Closing:
    """Close the tenant: its status follows."""
    statement = insert(closings).values(tenant_id=tenant_id, id=closing_id, reference=reference).returning(closings)
    return _closing((await connection.execute(statement)).mappings().one())


async def last_closing(connection: AsyncConnection, tenant_id: UUID) -> Closing | None:
    """The open one, or else the newest by the database's clock: ids carry the time of the operator's machine."""
    newest = (closings.c.reopened_at.is_(None).desc(), closings.c.closed_at.desc())
    query = select(closings).where(closings.c.tenant_id == tenant_id).order_by(*newest).limit(1)
    row = (await connection.execute(query)).mappings().first()
    return None if row is None else _closing(row)


async def reopen(connection: AsyncConnection, tenant_id: UUID, closing_id: UUID) -> None:
    """End the closing: the tenant is active again and its work is no longer on hold."""
    mine = (closings.c.tenant_id == tenant_id) & (closings.c.id == closing_id)
    await connection.execute(update(closings).where(mine).values(reopened_at=func.now()))


def _closing(row: RowMapping) -> Closing:
    return Closing(row["id"], row["reference"], row["closed_at"], row["erase_after"], row["reopened_at"])
