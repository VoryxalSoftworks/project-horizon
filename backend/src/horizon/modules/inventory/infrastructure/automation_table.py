"""`inventory.replenishment_automation` (migration 7d2b5e9c4a16): a tenant's row. Every function runs inside a tenant
transaction. Its trigger makes the scheduler look at the tenant at `due_at`."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import Boolean, Column, Date, DateTime, MetaData, Row, Table, Uuid, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.modules.inventory.domain.automatic import Automation, Wanted, settled_at

automation = Table(
    "replenishment_automation",
    MetaData(schema="inventory"),
    Column("tenant_id", Uuid, primary_key=True),
    Column("automatic", Boolean, nullable=False),
    Column("first_event_at", DateTime(timezone=True)),
    Column("last_event_at", DateTime(timezone=True)),
    Column("due_at", DateTime(timezone=True)),
    Column("balance_snapshot_id", Uuid),
    Column("balance_day", Date),
    Column("decided_at", DateTime(timezone=True)),
)
_NOTHING = Automation(True, None, None, None, None)  # what a tenant without a row has


async def read(connection: AsyncConnection) -> Automation:
    row = (await connection.execute(select(automation))).first()
    return _NOTHING if row is None else _automation(row)


async def lock(connection: AsyncConnection, tenant_id: UUID) -> Automation:
    """The tenant's row, made if it has none. Until this transaction ends, no other changes it."""
    await connection.execute(insert(automation).values(tenant_id=tenant_id).on_conflict_do_nothing())
    return _automation((await connection.execute(select(automation).with_for_update())).one())


async def want(connection: AsyncConnection, row: Automation, now: datetime) -> None:
    """An event of `now` wants a calculation. Under `lock`, which gave `row`."""
    first = now if row.wanted is None else min(row.wanted.first, now)
    wanted = Wanted(first, now if row.wanted is None else max(row.wanted.last, now))
    await _set(connection, first_event_at=first, last_event_at=wanted.last, due_at=settled_at(wanted))


async def want_nothing(connection: AsyncConnection) -> None:
    """Under `lock`."""
    await _set(connection, first_event_at=None, last_event_at=None, due_at=None)


async def set_balances(connection: AsyncConnection, snapshot_id: UUID, day: date) -> None:
    """Under `lock`."""
    await _set(connection, balance_snapshot_id=snapshot_id, balance_day=day)


async def set_automatic(connection: AsyncConnection, automatic: bool) -> None:
    """Under `lock`. Turned off, it wants nothing any more: call `want_nothing` first."""
    await _set(connection, automatic=automatic)


async def decided(connection: AsyncConnection, tenant_id: UUID, now: datetime) -> None:
    """Somebody decided on a suggestion."""
    new = insert(automation).values(tenant_id=tenant_id, decided_at=now)
    await connection.execute(
        new.on_conflict_do_update(index_elements=["tenant_id"], set_={"decided_at": new.excluded.decided_at})
    )


async def _set(connection: AsyncConnection, **values: object) -> None:
    await connection.execute(update(automation).values(**values))  # RLS: the tenant's one row


def _automation(row: Row[Any]) -> Automation:
    wanted = None if row.first_event_at is None else Wanted(row.first_event_at, row.last_event_at)
    return Automation(row.automatic, wanted, row.balance_snapshot_id, row.balance_day, row.decided_at)
