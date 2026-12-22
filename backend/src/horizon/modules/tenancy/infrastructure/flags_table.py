"""The tenancy.feature_flags table (migration 20261214_0100_feature_flags): a tenant's choices of feature flags.
A tenant table under forced RLS: a transaction sees only the rows of the tenant it is bound to."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import Boolean, Column, DateTime, MetaData, Table, Text, Uuid, func, select, update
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
    """Set the tenant's choice for `key`; the choice it replaces, None when it had made none.

    The insert waits for a concurrent change of the same flag to end and then does nothing, and the update locks
    the row until this transaction ends: two changes of one flag are applied, and recorded, one after the other.
    """
    inserted = await connection.execute(
        insert(feature_flags)
        .values(tenant_id=tenant_id, key=key, enabled=enabled)
        .on_conflict_do_nothing(index_elements=["tenant_id", "key"])
        .returning(feature_flags.c.key)
    )
    if inserted.first() is not None:
        return None
    mine = (feature_flags.c.tenant_id == tenant_id) & (feature_flags.c.key == key)  # the policy, repeated
    found = await connection.execute(select(feature_flags.c.enabled).where(mine).with_for_update())
    previous: bool = found.scalar_one()
    if previous is not enabled:
        await connection.execute(
            update(feature_flags).where(feature_flags.c.key == key).values(enabled=enabled, changed_at=func.now())
        )
    return previous
