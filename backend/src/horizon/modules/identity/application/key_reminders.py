"""Telling tenant admins that the key of their company's directory ends (issue #592): the scheduler's side. It starts no
workflow, since all of it is one short transaction.

The event and the mark that it was told are written together, so a look that is repeated, late, or made by two
schedulers at once tells once. The notifications module writes the notices (`identity.scim_key_ending`)."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select

from horizon.core.ids import uuid7
from horizon.core.outbox import write_event
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.identity.domain.key_reminders import REMINDER_ITEM, SCIM_KEY_ENDING_TOPIC, look
from horizon.modules.identity.infrastructure import keys_table


async def remind_of_scim_keys(
    unit_of_work: UnitOfWork, context: TenantContext, item_id: str, now: datetime
) -> datetime | None:
    """The scheduler's starter for a `scim-key-reminder` row: tell what is to be told, and say when to look again. None
    when no key ends any more, until one is made or revoked."""
    if item_id != REMINDER_ITEM:
        return None  # not a row that a change of the keys writes: drop it
    async with unit_of_work.transaction(context) as connection:
        await keys_table.lock_keys(connection, context.tenant_id)
        seen = look(await keys_table.lock_ending(connection), now)
        if seen.tell:
            today = (await connection.execute(select(func.now()))).scalar_one().date()
            for day in seen.tell:
                # The days that are left on the event's own day. No id: the notice names no key.
                left = {"days_left": (day - today).days}
                await write_event(connection, context, uuid7(), SCIM_KEY_ENDING_TOPIC, left)
        for key_id, days in seen.told.items():
            await keys_table.set_reminded(connection, key_id, days)
    return seen.next_at
