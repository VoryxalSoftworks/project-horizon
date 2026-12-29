"""What was said of a tenant's feature flags: its own choices in `tenancy.feature_flags` (migration
20261214_0100_feature_flags), and the platform's decisions in `tenancy.platform_flags` (migration
20261229_1700_platform_flags), which only the admin console's database role writes. Tenant tables under forced RLS: a
transaction sees only the rows of the tenant it is bound to."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import (
    Boolean,
    Column,
    ColumnElement,
    DateTime,
    Integer,
    MetaData,
    Table,
    Text,
    Uuid,
    func,
    literal,
    select,
    union_all,
    update,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.modules.tenancy.domain.flags import PlatformDecision, Said

READ_LIMIT = 30  # seconds the database may take to say what was said, whatever the process's own limit is

_metadata = MetaData(schema="tenancy")
feature_flags = Table(
    "feature_flags",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("key", Text, primary_key=True),
    Column("enabled", Boolean, nullable=False),
    Column("changed_at", DateTime(timezone=True), nullable=False),
)

platform_flags = Table(
    "platform_flags",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("key", Text, primary_key=True),
    Column("enabled", Boolean),  # null: the decision was given back
    Column("version", Integer, nullable=False),
    Column("changed_at", DateTime(timezone=True), nullable=False),
)


async def read_said(connection: AsyncConnection) -> Said:
    """What the bound tenant and the platform said of its flags. One statement, whose time limit bounds how old the
    answer can be (`tenancy.application.flags`). The limit holds until the transaction ends."""
    await connection.execute(select(func.set_config("statement_timeout", f"{READ_LIMIT}s", True)))
    is_platform = literal(True).label("is_platform")
    is_tenant = literal(False).label("is_platform")
    rows = await connection.execute(
        union_all(
            select(is_tenant, feature_flags.c.key, feature_flags.c.enabled),
            select(is_platform, platform_flags.c.key, platform_flags.c.enabled).where(
                platform_flags.c.enabled.is_not(None)
            ),
        )
    )
    said = Said()
    for by_platform, key, enabled in rows:
        (said.platform if by_platform else said.tenant)[key] = enabled
    return said


async def read_decisions(connection: AsyncConnection) -> dict[str, PlatformDecision]:
    """The platform's decisions for the bound tenant, by flag key, those given back included."""
    rows = await connection.execute(select(platform_flags.c.key, platform_flags.c.enabled, platform_flags.c.version))
    return {key: PlatformDecision(enabled, version) for key, enabled, version in rows}


async def is_decided(connection: AsyncConnection, key: str) -> bool:
    """Whether the platform decides the flag for the bound tenant."""
    found = await connection.execute(select(platform_flags.c.enabled).where(platform_flags.c.key == key))
    return found.scalar_one_or_none() is not None


async def hold_decision(connection: AsyncConnection, tenant_id: UUID, key: str) -> PlatformDecision:
    """The platform's decision on `key`, held until the transaction ends. The insert waits for a first decision made at
    the same time, so there is always one row to hold, and changes come one by one."""
    await connection.execute(
        insert(platform_flags)
        .values(tenant_id=tenant_id, key=key, enabled=None, version=0)
        .on_conflict_do_nothing(index_elements=["tenant_id", "key"])
    )
    held = select(platform_flags.c.enabled, platform_flags.c.version).where(_decision(tenant_id, key))
    enabled, version = (await connection.execute(held.with_for_update())).one()
    return PlatformDecision(enabled, version)


async def write_decision(connection: AsyncConnection, tenant_id: UUID, key: str, decision: PlatformDecision) -> None:
    """Replace a decision that `hold_decision` holds."""
    await connection.execute(
        update(platform_flags)
        .where(_decision(tenant_id, key))
        .values(enabled=decision.enabled, version=decision.version, changed_at=func.now())
    )


def _decision(tenant_id: UUID, key: str) -> ColumnElement[bool]:
    return (platform_flags.c.tenant_id == tenant_id) & (platform_flags.c.key == key)  # the policy, repeated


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
