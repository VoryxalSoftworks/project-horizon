"""Forecast run schedules (issue #270, ADR-0020): saved by the API from a verified tenant context, started by the
scheduler (`horizon.entrypoints.scheduler`) through `start_scheduled_run`.

Saving a schedule writes its row in `core.due_work` in the same transaction: the next due time, or none while it
is paused. A start reads the schedule in the tenant's context (RLS): a due row whose tenant has no such schedule
starts nothing. It imports nothing from the `ml` dependency group: the API and the scheduler run it.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

from horizon.core.http.pagination import PageParams
from horizon.core.outbox import write_event
from horizon.core.recurrence import Recurrence
from horizon.core.schedules import StartLater, drop_due, put_due
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit import api as audit
from horizon.modules.forecasting.application.comparison import comparable
from horizon.modules.forecasting.application.run_places import start_in_place
from horizon.modules.forecasting.domain.errors import RunLimitReached
from horizon.modules.forecasting.domain.run_places import WAIT_FOR_PLACE, RunCaps, RunPlace
from horizon.modules.forecasting.domain.runs import SCOPE, RunManifest, compared_with
from horizon.modules.forecasting.domain.schedules import (
    MAX_SCHEDULES,
    MISSED_TOPIC,
    SCHEDULE_KIND,
    InvalidSchedule,
    RunSchedule,
    ScheduleLimitReached,
    ScheduleNotFound,
    missed_event_id,
    period_start,
    scheduled_run_id,
)
from horizon.modules.forecasting.infrastructure import runs_table, schedules_table
from horizon.modules.ingestion import api as ingestion

logger = logging.getLogger("horizon.forecasting")

SCHEDULE = "forecast_schedule"  # the audit target type
_INSTANT = timedelta(microseconds=1)
_LOOK_BACK = timedelta(days=8)  # longer than between two due times of any schedule
_SCHEDULER = audit.Actor.system(SCHEDULE_KIND)
# The last argument is the user who last saved the schedule, None when it is not known.
type StartRun = Callable[[TenantContext, RunManifest, RunPlace, str | None], Awaitable[None]]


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
    """Create or change the scope's schedule. Its next start is the first due time after `now`. Saving it again
    unchanged keeps the start that is due, even one a little late, so a repeated save never skips a period."""
    if not SCOPE.fullmatch(scope):
        raise InvalidSchedule("a scope is lowercase letters, digits, '_' and '-', starting with a letter")
    async with unit_of_work.transaction(context) as connection:
        before = await schedules_table.get_schedule(connection, scope)
        if before is None and await schedules_table.count_schedules(connection) >= MAX_SCHEDULES:
            raise ScheduleLimitReached(f"a tenant has at most {MAX_SCHEDULES} forecast schedules")
        schedule = await schedules_table.put_schedule(
            connection, context.tenant_id, scope, recurrence, paused, actor.user_id
        )
        unchanged = before is not None and before.recurrence == recurrence and not before.paused
        if paused:
            await drop_due(connection, context.tenant_id, SCHEDULE_KIND, scope)
        elif not unchanged:
            await drop_due(connection, context.tenant_id, SCHEDULE_KIND, scope)  # with its wait for a place
            await put_due(connection, context.tenant_id, SCHEDULE_KIND, scope, recurrence.next_after(now))
        details = {
            "every": recurrence.every,
            "weekday": recurrence.weekday,
            "at": recurrence.at.isoformat(),
            "time_zone": recurrence.time_zone,
            "paused": paused,
        }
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


def newest_due(recurrence: Recurrence, due_at: datetime, now: datetime) -> datetime:
    """The due time that takes over from `due_at`: the last one up to `now`, however many were missed, or the next."""
    newest = recurrence.next_after(max(due_at, now - _LOOK_BACK))
    while (later := recurrence.next_after(newest)) <= now:
        newest = later
    return newest


async def start_scheduled_run(
    unit_of_work: UnitOfWork,
    start: StartRun,
    context: TenantContext,
    scope: str,
    due_at: datetime,
    now: datetime,
    caps: RunCaps,
) -> datetime | None:
    """Start the scope's run due at `due_at`, and return when the schedule is due next (None: not any more).

    The run repeats the scope's published run (configuration, horizon, grain) on the newest snapshot of its grain,
    as of the period of the due date in the schedule's time zone. When that run had an inventory snapshot, this one
    has the newest of its grain; when it had none, this one has none. Its models are compared with the published
    run's (#402), so its configuration names that run. Nothing is started, and the schedule stays, when
    the scope has no published run (nothing to repeat), when that run exists already (a daily schedule on weekly
    data, say: same snapshots, same as-of date), or when `due_at` is not one of the schedule's due times.

    While the tenant has no free place (`start_in_place`), the start waits (`StartLater`) and takes the newest snapshot
    when it is looked at again. It is given up when the schedule's next due time comes first: the audit log has it, and
    `saved_by` is told, once however often the same due time is given up. A snapshot past the series cap is
    the worker's to refuse, so that the run is there as failed and `saved_by` is told."""
    async with unit_of_work.transaction(context) as connection:
        schedule = await schedules_table.get_schedule(connection, scope)
        published = await runs_table.published_run_id(connection, scope)
        run = await runs_table.get_run(connection, published) if published is not None else None
    if schedule is None or schedule.paused:
        return None
    following = schedule.recurrence.next_after(now)
    if schedule.recurrence.next_after(due_at - _INSTANT) != due_at:  # a row this schedule never made
        logger.warning("scheduled forecast run skipped: not one of its due times", extra={"scope": scope})
        return following
    if run is None:
        logger.info("scheduled forecast run skipped: the scope has no published run", extra={"scope": scope})
        return following
    based_on = await ingestion.get_snapshot(unit_of_work, context, run.snapshot_id)
    latest = await ingestion.latest_demand_snapshot(unit_of_work, context, based_on.grain) or based_on
    as_of = period_start(schedule.recurrence.local_date(due_at), latest.grain.bucket)
    inventory_id = run.inventory_snapshot_id
    if inventory_id is not None:
        inventory = await ingestion.get_inventory_snapshot(unit_of_work, context, inventory_id)
        newest = await ingestion.latest_inventory_snapshot(unit_of_work, context, inventory.grain)
        inventory_id = (newest or inventory).id
    backtest = run.configuration["backtest"]
    assert isinstance(backtest, dict) and isinstance(holdout := backtest["horizon"], int)  # as every configuration
    compared = await comparable(unit_of_work, context, run, grain=latest.grain, as_of=as_of, holdout=holdout)
    configuration = compared_with(run.configuration, run.id if compared else None)
    manifest = RunManifest(scope, latest.id, as_of, run.horizon, configuration, inventory_id)
    values = {
        "scope": scope,
        "snapshot_id": latest.id,
        "inventory_snapshot_id": inventory_id,
        "as_of": as_of,
        "horizon": run.horizon,
    }
    async with unit_of_work.transaction(context) as connection:
        # The published run is compared with another run than this one would be: its own configuration tells whether
        # this one would only repeat it.
        same = await runs_table.same_run(
            connection, {**values, "configuration_sha256": manifest.configuration_sha256}
        ) or await runs_table.same_run(connection, {**values, "configuration_sha256": run.configuration_sha256})
    if same is not None:
        logger.info("scheduled forecast run skipped: the same run exists", extra={"scope": scope})
        return following
    run_id = scheduled_run_id(context.tenant_id, scope, due_at)
    try:
        async with unit_of_work.transaction(context) as connection:
            await start_in_place(
                connection, context, run_id, caps, lambda place: start(context, manifest, place, schedule.saved_by)
            )
    except RunLimitReached:
        later = schedule.recurrence.next_after(due_at)
        if now + WAIT_FOR_PLACE < later:
            raise StartLater(WAIT_FOR_PLACE) from None
        logger.warning("scheduled forecast run given up: no place was free", extra={"scope": scope})
        async with unit_of_work.transaction(context) as connection:
            event_id = missed_event_id(context.tenant_id, scope, due_at)
            payload = {"scope": scope, "requested_by": schedule.saved_by}
            if await write_event(connection, context, event_id, MISSED_TOPIC, payload):  # not by an earlier pass
                await audit.record(
                    connection,
                    context.tenant_id,
                    _SCHEDULER,
                    "forecast_schedule.missed",
                    target=(SCHEDULE, scope),
                    details={"due_at": due_at.isoformat()},
                )
        return newest_due(schedule.recurrence, due_at, now)
    return following
