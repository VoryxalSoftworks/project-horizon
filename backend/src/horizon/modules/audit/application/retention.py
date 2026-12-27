"""Retention of the audit log (02-data-platform §6).

**Addresses** (issue #498): the address and the browser of an event go 6 months after it, tenant by tenant. The rule is
`audit.clear_addresses` in the database, which keeps them while the tenant is on hold: this code names no event.

**Months** (issue #464): a month goes, for every tenant at once, 5 years after it ended. The rule is
`audit.drop_expired_month` in the database: this code names no month. Any tenant's daily audit may call it, and all but
the first find nothing to do. No audit event records it, since an event belongs to one tenant: the database lists the
month in `audit.dropped_months`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.infrastructure import events_table

CLEAR_BATCH = 5_000  # events a transaction: about 0.2 s
CLEAR_MOST = 1_000_000  # events a run: the rest goes the next day


@dataclass(frozen=True, slots=True)
class AddressClearing:
    cleared: int  # events
    held: bool  # the tenant is on hold: nothing goes
    more: bool  # it stopped at `most`, and more may be due


async def clear_addresses(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    *,
    clock: datetime,
    batch: int = CLEAR_BATCH,
    most: int = CLEAR_MOST,
) -> AddressClearing:
    """Clear what is due, a transaction for each batch. `clock` is this process's: the earlier of it and the database's
    counts, so that the check, which has this clock too, never finds one of these events cleared early."""
    total = 0
    while total < most:
        async with unit_of_work.transaction(context) as connection:
            outcome, cleared = await events_table.clear_addresses(connection, batch, clock)
        total += cleared
        if outcome == "held" or cleared < batch:
            return AddressClearing(total, held=outcome == "held", more=False)
    return AddressClearing(total, held=False, more=True)


@dataclass(frozen=True, slots=True)
class MonthDrop:
    outcome: str  # dropped, none, held, waiting or busy (migration e2b7f4a91c60)
    month: date | None  # the one that went


async def drop_expired_month(unit_of_work: UnitOfWork, context: TenantContext, *, clock: datetime) -> MonthDrop:
    """`clock` is this process's: the database refuses one that is a day away from its own."""
    async with unit_of_work.transaction(context) as connection:
        return MonthDrop(*await events_table.drop_expired_month(connection, clock))
