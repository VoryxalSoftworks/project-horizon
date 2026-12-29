"""Purchase calculations that start by themselves (06-inventory-optimization §6, issue #553).

An event only marks that the tenant wants a calculation: a plan was published, or newer stock balances were loaded. The
scheduler looks at the mark and starts one when `domain.automatic` lets it. Light: the scheduler, the API and the
outbox's worker import it, so nothing here may need the `ml` group.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import date, datetime
from uuid import UUID

from horizon.core.outbox import Consumer, Event, first_delivery
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit import api as audit
from horizon.modules.ingestion import api as ingestion
from horizon.modules.inventory.application.recommendations import FindPlan, request_calculation_in
from horizon.modules.inventory.domain.automatic import (
    GIVE_UP,
    LOOK,
    START_KIND,
    URGENT_TOPIC,
    Inputs,
    Wanted,
    is_new,
    may_start_at,
    newer,
)
from horizon.modules.inventory.infrastructure import automation_table
from horizon.modules.inventory.infrastructure import recommendations_table as table
from horizon.modules.planning import api as planning

__all__ = ["START_KIND", "URGENT_TOPIC", "advance", "consumers", "is_automatic", "set_automatic"]

SETTINGS = "replenishment_settings"  # the audit target's type
Start = Callable[[TenantContext, UUID], Awaitable[None]]  # of a calculation's workflow, unless it runs
logger = logging.getLogger("horizon.inventory")


# ---- the setting ------------------------------------------------------------------------------------------- #


async def is_automatic(unit_of_work: UnitOfWork, context: TenantContext) -> bool:
    async with unit_of_work.transaction(context) as connection:
        return (await automation_table.read(connection)).automatic


async def set_automatic(
    unit_of_work: UnitOfWork, context: TenantContext, automatic: bool, *, actor: audit.Actor
) -> None:
    """Turning it off drops what was wanted, and turning it on catches up: it counts as an event. A calculation that
    runs goes on. Saving what is set records nothing."""
    async with unit_of_work.transaction(context) as connection:
        row = await automation_table.lock(connection, context.tenant_id)
        if row.automatic == automatic:
            return
        if not automatic:
            await automation_table.want_nothing(connection)
        await automation_table.set_automatic(connection, automatic)
        if automatic:
            await automation_table.want(connection, row, await table.clock(connection))
        await audit.record(
            connection,
            context.tenant_id,
            actor,
            "replenishment_settings.changed",
            target=(SETTINGS, context.tenant_id),
            details={"automatic": automatic},
        )


# ---- the events -------------------------------------------------------------------------------------------- #


def consumers(unit_of_work: UnitOfWork) -> Sequence[Consumer]:
    """The outbox consumers: each marks that a calculation is wanted, unless the tenant turned that off."""

    async def on_published(context: TenantContext, event: Event) -> None:
        async with unit_of_work.transaction(context) as connection:
            if not await first_delivery(connection, context, published, event):
                return
            row = await automation_table.lock(connection, context.tenant_id)
            if row.automatic:
                await automation_table.want(connection, row, await table.clock(connection))

    async def on_balances(context: TenantContext, event: Event) -> None:
        snapshot_id = UUID(str(event.payload["snapshot_id"]))
        day = date.fromisoformat(str(event.payload["last_day"]))
        async with unit_of_work.transaction(context) as connection:
            if not await first_delivery(connection, context, balances, event):
                return
            row = await automation_table.lock(connection, context.tenant_id)
            if not newer(snapshot_id, day, row.balance_snapshot_id, row.balance_day):
                return  # an older file, or a snapshot told again after its first event was purged
            await automation_table.set_balances(connection, snapshot_id, day)  # also while it is off: to catch up
            if row.automatic:
                await automation_table.want(connection, row, await table.clock(connection))

    published = Consumer("inventory.on_version_published", planning.PUBLISHED_TOPIC, on_published)
    balances = Consumer("inventory.on_balances_loaded", ingestion.BALANCES_LOADED_TOPIC, on_balances)
    return (published, balances)


# ---- the start, by the scheduler --------------------------------------------------------------------------- #


async def advance(
    unit_of_work: UnitOfWork, context: TenantContext, now: datetime, *, find_plan: FindPlan, start: Start
) -> datetime | None:
    """Start the calculation that is wanted, if it may start. Returns when to look again; None when nothing is wanted.

    `find_plan` gives a published plan's run and last edit, and `start` starts the workflow. When `start` fails, the
    calculation is there already, and the next look starts that same one."""
    async with unit_of_work.transaction(context) as connection:
        running = await table.running_calculation(connection)
        row = await automation_table.read(connection)
        last = await table.last_inputs(connection)
    if running is not None:
        await start(context, running)  # nothing, unless its start was lost
        return None if row.wanted is None else now + LOOK
    if row.wanted is None:
        return None
    if (at := may_start_at(row.wanted, row.decided_at)) > now:
        return at

    plan = await planning.plan_to_buy_from(unit_of_work, context, None if last is None else last.plan_version_id)
    if plan is None or not await ingestion.list_inventory_versions(unit_of_work, context):
        await _drop(unit_of_work, context, row.wanted)  # the event that brings the missing one asks again
        return None
    try:
        run_id, edits_seq = await find_plan(context, plan)
    except (planning.AdjustmentsPending, planning.GridNotReady, planning.GridLoadFailed) as error:
        if now - row.wanted.first < GIVE_UP:
            return now + LOOK
        logger.warning(
            "no purchase calculation: the plan did not load", extra={"plan_version_id": str(plan), "code": error.code}
        )
        await _drop(unit_of_work, context, row.wanted)
        return None
    except (planning.PlanVersionNotFound, planning.PlanVersionWrongState):  # another replaced it just now
        return now + LOOK

    async with unit_of_work.transaction(context) as connection:
        # The order of every decision: the lock of the tenant's suggestions, then this row.
        await table.lock_recommendations(connection, context.tenant_id)
        current = await automation_table.lock(connection, context.tenant_id)
        if current.wanted is None:  # turned off meanwhile, or another look started it
            return None
        if current.wanted != row.wanted:  # another event came: `plan` may be the one it replaced
            return now + LOOK
        if (at := may_start_at(current.wanted, current.decided_at)) > now:  # somebody decided meanwhile
            return at
        if await table.running_calculation(connection) is not None:  # somebody asked for one meanwhile
            return now + LOOK
        await automation_table.want_nothing(connection)
        inputs = Inputs(plan, edits_seq, current.balance_snapshot_id, current.balance_day)
        if not is_new(inputs, await table.last_inputs(connection)):
            return None
        actor = audit.Actor.system(START_KIND)
        made = await request_calculation_in(connection, context, plan, run_id, edits_seq, actor=actor)
    await start(context, made.id)  # after the commit: the worker finds the row
    return None


async def _drop(unit_of_work: UnitOfWork, context: TenantContext, seen: Wanted) -> None:
    """Want nothing any more, unless another event came since `seen`: that one has made the tenant due again."""
    async with unit_of_work.transaction(context) as connection:
        row = await automation_table.lock(connection, context.tenant_id)
        if row.wanted == seen:
            await automation_table.want_nothing(connection)
