"""Telling tenant admins that a certificate or the client secret of their connection ends (issue #546): the scheduler's
side. It starts no workflow, since all of it is one short transaction.

The event and the mark that it was told are written together, so a look that is repeated, late, or made by two
schedulers at once tells each end once. The notifications module writes the notices (`tenancy.sso_ending`)."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select

from horizon.core.ids import uuid7
from horizon.core.outbox import write_event
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.tenancy.domain.sso_reminders import REMINDER_ITEM, SSO_ENDING_TOPIC, look
from horizon.modules.tenancy.infrastructure import sso_table


async def remind_of_sso(
    unit_of_work: UnitOfWork, context: TenantContext, item_id: str, now: datetime
) -> datetime | None:
    """The scheduler's starter for an `sso-reminder` row: tell what is to be told, and say when to look again. None
    when nothing of the connection ends any more, until the connection changes."""
    if item_id != REMINDER_ITEM:
        return None  # not a row that a change of the connection writes: drop it
    async with unit_of_work.transaction(context) as connection:
        found = await sso_table.lock_reminded(connection)
        if found is None:
            return None
        asked, told = found
        seen = look(asked, told, now)
        if seen.tell:
            today = (await connection.execute(select(func.now()))).scalar_one().date()
            for day in seen.tell:
                # The days that are left on the event's own day, and never the date that somebody typed.
                await write_event(connection, context, uuid7(), SSO_ENDING_TOPIC, {"days_left": (day - today).days})
        if seen.told != told:
            await sso_table.set_reminded(connection, seen.told)
    return seen.next_at
