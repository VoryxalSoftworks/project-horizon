"""Retention of the audit log (issue #464, 02-data-platform §6): a month goes, for every tenant at once, 5 years after
it ended.

The rule is `audit.drop_expired_month` in the database: this code names no month. Any tenant's daily audit may call it,
and all but the first find nothing to do. No audit event records it, since an event belongs to one tenant: the database
lists the month in `audit.dropped_months`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.infrastructure import events_table


@dataclass(frozen=True, slots=True)
class MonthDrop:
    outcome: str  # dropped, none, held, waiting or busy (migration e2b7f4a91c60)
    month: date | None  # the one that went


async def drop_expired_month(unit_of_work: UnitOfWork, context: TenantContext, *, clock: datetime) -> MonthDrop:
    """`clock` is this process's: the database refuses one that is a day away from its own."""
    async with unit_of_work.transaction(context) as connection:
        return MonthDrop(*await events_table.drop_expired_month(connection, clock))
