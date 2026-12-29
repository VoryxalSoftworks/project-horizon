"""The table tenancy.data_scopes (migration 20261229_1600_data_scopes), a tenant table under forced RLS. The API reads
it and adds rows; nothing changes or deletes one."""

from __future__ import annotations

from collections.abc import Collection
from uuid import UUID

from sqlalchemy import BigInteger, Column, DateTime, MetaData, Table, Text, Uuid, insert, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.data_scope import DataScope, Limit, limits_from_json, limits_to_json

data_scopes = Table(
    "data_scopes",
    MetaData(schema="tenancy"),
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("seq", BigInteger),
    Column("user_id", Text, nullable=False),
    Column("limits", JSONB, nullable=False),
    Column("set_by", Text, nullable=False),
    Column("created_at", DateTime(timezone=True)),
)


async def lock_scope(connection: AsyncConnection, tenant_id: UUID, user_id: str) -> None:
    """Changes to one user's scope are decided one after the other, until the transaction ends."""
    key = f"tenancy.data_scope:{tenant_id}:{user_id}"
    await connection.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})


async def read_scope(connection: AsyncConnection, user_id: str) -> DataScope | None:
    """The user's scope now; None when none was set, or it was taken away."""
    query = select(data_scopes.c.id, data_scopes.c.limits).where(data_scopes.c.user_id == user_id)
    row = (await connection.execute(query.order_by(data_scopes.c.seq.desc()).limit(1))).one_or_none()
    if row is None or not row.limits:
        return None
    return DataScope(row.id, limits_from_json(row.limits))


async def read_scopes(connection: AsyncConnection, user_ids: Collection[str]) -> dict[str, DataScope]:
    """The scopes of those of these users who have one now."""
    query = select(data_scopes.c.user_id, data_scopes.c.id, data_scopes.c.limits).distinct(data_scopes.c.user_id)
    query = query.where(data_scopes.c.user_id.in_(user_ids)).order_by(data_scopes.c.user_id, data_scopes.c.seq.desc())
    return {
        row.user_id: DataScope(row.id, limits_from_json(row.limits))
        for row in await connection.execute(query)
        if row.limits
    }


async def add_scope(
    connection: AsyncConnection, tenant_id: UUID, id_: UUID, user_id: str, limits: tuple[Limit, ...], set_by: str
) -> None:
    """The scope the user has from now on; without limits, none."""
    values = limits_to_json(limits)
    await connection.execute(
        insert(data_scopes).values(tenant_id=tenant_id, id=id_, user_id=user_id, limits=values, set_by=set_by)
    )
