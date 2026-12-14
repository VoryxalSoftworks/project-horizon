"""The tenancy.feature_flags table (migration 20261214_0100_feature_flags): a tenant's choices of feature flags.
A tenant table under forced RLS: a transaction sees only the rows of the tenant it is bound to."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import Boolean, Column, DateTime, MetaData, Table, Text, Uuid, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

feature_flags = Table(
    "feature_flags",
    MetaData(schema="tenancy"),
    Column("tenant_id", Uuid, primary_key=True),
    Column("key", Text, primary_key=True),
    Column("enabled", Boolean, nullable=False),
    Column("changed_at", DateTime(timezone=True), nullable=False),
)


async def read_choices(connection: AsyncConnection) -> dict[str, bool]:
    """The bound tenant's choices, by flag key."""
    rows = await connection.execute(select(feature_flags.c.key, feature_flags.c.enabled))
    return {key: enabled for key, enabled in rows}


async def write_choice(connection: AsyncConnection, tenant_id: UUID, key: str, enabled: bool) -> bool | None:
    """Set the tenant's choice for `key`; the choice it replaces, None when it had made none. Locks the row
    until the transaction ends, so two changes of one flag are recorded one after the other."""
    found = await connection.execute(
        select(feature_flags.c.enabled).where(feature_flags.c.key == key).with_for_update()
    )
    previous = found.scalar_one_or_none()
    statement = insert(feature_flags).values(tenant_id=tenant_id, key=key, enabled=enabled)
    changes = {"enabled": enabled, "changed_at": func.now()}
    await connection.execute(statement.on_conflict_do_update(index_elements=["tenant_id", "key"], set_=changes))
    return previous
