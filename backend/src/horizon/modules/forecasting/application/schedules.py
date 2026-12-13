"""Forecast run schedules (issue #270, ADR-0020): saved by the API from a verified tenant context, started by the
scheduler (`horizon.entrypoints.scheduler`) through `start_scheduled_run`.

Saving a schedule writes its row in `core.due_work` in the same transaction: the next due time, or none while it
is paused. A start reads the schedule in the tenant's context (RLS): a due row whose tenant has no such schedule
starts nothing. It imports nothing from the `ml` dependency group: the API and the scheduler run it.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from uuid import UUID

from horizon.core.http.pagination import PageParams
from horizon.core.recurrence import Recurrence
from horizon.core.schedules import drop_due, put_due
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit import api as audit
from horizon.modules.forecasting.domain.runs import SCOPE, RunManifest
from horizon.modules.forecasting.domain.schedules import (
    SCHEDULE_KIND,
    InvalidSchedule,
    RunSchedule,
    ScheduleNotFound,
    period_start,
    scheduled_run_id,
)
from horizon.modules.forecasting.infrastructure import runs_table, schedules_table
from horizon.modules.ingestion import api as ingestion

logger = logging.getLogger("horizon.forecasting")

SCHEDULE = "forecast_schedule"  # the audit target type
type StartRun = Callable[[TenantContext, RunManifest, UUID], Awaitable[None]]


async def save_schedule(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    scope: str,
    recurrence: Recurrence,
    *,
    paused: bool,
    actor: audit.Actor,
    now: datetime,
) -> RunSchedule:
    """Create or change the scope's schedule. Its next start is the first due time after `now`."""
    if not SCOPE.fullmatch(scope):
        raise InvalidSchedule("a scope is lowercase letters, digits, '_' and '-', starting with a letter")
    async with unit_of_work.transaction(context) as connection:
        schedule = await schedules_table.put_schedule(connection, context.tenant_id, scope, recurrence, paused)
        if paused:
            await drop_due(connection, context.tenant_id, SCHEDULE_KIND, scope)
        else:
            await put_due(connection, context.tenant_id, SCHEDULE_KIND, scope, recurrence.next_after(now))
        details = {"every": recurrence.every, "paused": paused}
        await audit.record(
            connection, context.tenant_id, actor, "forecast_schedule.saved", target=(SCHEDULE, scope), details=details
        )
    return schedule


async def list_schedules(
    unit_of_work: UnitOfWork, context: TenantContext, page: PageParams
) -> tuple[list[RunSchedule], str | None]:
    async with unit_of_work.transaction(context) as connection:
        return await schedules_table.list_schedules(connection, page)


async def delete_schedule(unit_of_work: UnitOfWork, context: TenantContext, scope: str, *, actor: audit.Actor) -> None:
    async with unit_of_work.transaction(context) as connection:
        if not await schedules_table.delete_schedule(connection, scope):
            raise ScheduleNotFound("no schedule for this scope")
        await drop_due(connection, context.tenant_id, SCHEDULE_KIND, scope)
        await audit.record(connection, context.tenant_id, actor, "forecast_schedule.deleted", target=(SCHEDULE, scope))


async def start_scheduled_run(
    unit_of_work: UnitOfWork,
    start: StartRun,
    context: TenantContext,
    scope: str,
    due_at: datetime,
    now: datetime,
) -> datetime | None:
    """Start the scope's run due at `due_at`, and return when the schedule is due next (None: not any more).

    The run repeats the scope's published run (configuration, horizon, grain) on the newest snapshot of its grain,
    as of the period of the due date in the schedule's time zone. A scope without a published run has nothing to
    repeat: the start is skipped and the schedule stays."""
    async with unit_of_work.transaction(context) as connection:
        schedule = await schedules_table.get_schedule(connection, scope)
        published = await runs_table.published_run_id(connection, scope)
        run = await runs_table.get_run(connection, published) if published is not None else None
    if schedule is None or schedule.paused:
        return None
    following = schedule.recurrence.next_after(now)
    if run is None:
        logger.info("scheduled forecast run skipped: the scope has no published run", extra={"scope": scope})
        return following
    based_on = await ingestion.get_snapshot(unit_of_work, context, run.snapshot_id)
    latest = await ingestion.latest_demand_snapshot(unit_of_work, context, based_on.grain) or based_on
    as_of = period_start(schedule.recurrence.local_date(due_at), latest.grain.bucket)
    manifest = RunManifest(scope, latest.id, as_of, run.horizon, run.configuration)
    await start(context, manifest, scheduled_run_id(context.tenant_id, scope, due_at))
    return following
