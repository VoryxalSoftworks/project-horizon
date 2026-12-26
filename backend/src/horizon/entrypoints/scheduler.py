"""The scheduler (ADR-0020): starts tenants' scheduled workflows when they fall due.

    python -m horizon.entrypoints.scheduler

It runs the API's image under the API's identity (the `api_rt` role, the right to issue tenant grants), because a
start needs a grant for its own workflow id and only the API's identity may issue one. Every `TICK_SECONDS` it leases
the oldest due rows of `core.due_work` (`horizon.core.schedules.run_due`) and starts them through their kind's
starter, 16 at a time; while ticks come back full it does not pause. Several replicas can run: they take disjoint
rows (`SKIP LOCKED`).

Metrics: `horizon.scheduler.starts` and `horizon.scheduler.failures` (counters), and `horizon.scheduler.lag`
(seconds since the oldest row that is due fell due). Alert when the lag stays above 10 minutes: starts are late.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import sys
from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from opentelemetry import metrics
from opentelemetry.metrics import CallbackOptions, Observation
from temporalio.client import Client

from horizon.core.clickhouse import check_runtime
from horizon.core.database import create_database_engine
from horizon.core.db_roles import API
from horizon.core.grants import TenantGrants, tenant_grants_from_settings
from horizon.core.logging import configure_logging
from horizon.core.schedules import Starter, due_lag, run_due
from horizon.core.settings import Settings, SettingsError, load_settings, refuse_job_credentials
from horizon.core.telemetry import configure_telemetry
from horizon.core.temporal import connect
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows import grant_runs_purge, idempotency_purge, outbox_dispatch
from horizon.core.workflows.runs import StartedRuns
from horizon.modules.audit import api as audit
from horizon.modules.billing import api as billing
from horizon.modules.forecasting.application.schedules import start_scheduled_run
from horizon.modules.forecasting.domain.retention import RETENTION_KIND
from horizon.modules.forecasting.domain.run_retention import RUN_RETENTION_KIND
from horizon.modules.forecasting.domain.runs import RunManifest
from horizon.modules.forecasting.domain.schedules import SCHEDULE_KIND
from horizon.modules.forecasting.workflows.retention_starter import start_due_retention, start_due_run_retention
from horizon.modules.forecasting.workflows.starter import start_forecast_run
from horizon.modules.notifications import api as notifications
from horizon.modules.planning import api as planning
from horizon.modules.tenancy import api as tenancy
from horizon.modules.webhooks import api as webhooks

logger = logging.getLogger("horizon.scheduler")

TICK_SECONDS = 30.0
LAG_ALERT_SECONDS = 600  # documented alert threshold (12-observability): starts are 10 minutes late


def starters(unit_of_work: UnitOfWork, client: Client, grants: TenantGrants) -> dict[str, Starter]:
    """Each kind of due work and what starts it."""
    runs = StartedRuns.in_postgres(unit_of_work)

    async def start_run(context: TenantContext, manifest: RunManifest, run_id: UUID, saved_by: str | None) -> None:
        await start_forecast_run(client, grants, runs, context, manifest, run_id=run_id, requested_by=saved_by)

    async def forecast_run(context: TenantContext, scope: str, due_at: datetime, now: datetime) -> datetime | None:
        return await start_scheduled_run(unit_of_work, start_run, context, scope, due_at, now)

    async def daily_usage(context: TenantContext, item_id: str, due_at: datetime, now: datetime) -> datetime | None:
        del item_id  # a tenant has one daily usage row
        return await billing.start_due_usage(client, grants, runs, context, due_at, now)

    async def retention(context: TenantContext, item_id: str, due_at: datetime, now: datetime) -> datetime | None:
        del item_id  # a tenant has one retention row
        return await start_due_retention(client, grants, runs, context, due_at, now)

    async def run_retention(context: TenantContext, item_id: str, due_at: datetime, now: datetime) -> datetime | None:
        del item_id  # a tenant has one row
        return await start_due_run_retention(client, grants, runs, context, due_at, now)

    async def plan_retention(context: TenantContext, item_id: str, due_at: datetime, now: datetime) -> datetime | None:
        del item_id  # a tenant has one row
        return await planning.start_due_plan_retention(client, grants, runs, context, due_at, now)

    async def daily_audit(context: TenantContext, item_id: str, due_at: datetime, now: datetime) -> datetime | None:
        return await audit.start_due_audit(client, grants, runs, context, item_id, due_at, now)

    async def notification_mail(
        context: TenantContext, item_id: str, due_at: datetime, now: datetime
    ) -> datetime | None:
        del due_at  # the starter reads what is due
        return await notifications.start_due_mail(client, grants, runs, unit_of_work, context, item_id, now)

    async def webhook_delivery(
        context: TenantContext, item_id: str, due_at: datetime, now: datetime
    ) -> datetime | None:
        del due_at  # the starter reads what is due
        return await webhooks.start_due_webhooks(client, grants, runs, unit_of_work, context, item_id, now)

    async def erased_records(context: TenantContext, item_id: str, due_at: datetime, now: datetime) -> datetime | None:
        del item_id, due_at  # one row a tenant; the function goes by the database's clock
        return await tenancy.expire_erased_records(unit_of_work, context, now)

    return {
        SCHEDULE_KIND: forecast_run,
        billing.DAILY_KIND: daily_usage,
        audit.AUDIT_KIND: daily_audit,
        RETENTION_KIND: retention,
        RUN_RETENTION_KIND: run_retention,
        planning.PLAN_RETENTION_KIND: plan_retention,
        notifications.MAIL_KIND: notification_mail,
        webhooks.WEBHOOK_KIND: webhook_delivery,
        tenancy.ERASED_RECORDS_KIND: erased_records,
        idempotency_purge.KIND: idempotency_purge.purge_starter(unit_of_work, client, grants),
        grant_runs_purge.KIND: grant_runs_purge.purge_starter(unit_of_work, client, grants),
        outbox_dispatch.KIND: outbox_dispatch.dispatch_starter(unit_of_work, client, grants),
    }


# Work that goes on while a tenant is not active: a closed one's log is sealed and checked until it is erased, and what
# an erased one keeps is deleted when its time is over. All other work waits, also of a kind added later.
WHILE_CLOSED = frozenset({audit.AUDIT_KIND, tenancy.ERASED_RECORDS_KIND})


async def run_scheduler(settings: Settings, stop: asyncio.Event | None = None) -> None:
    grants = tenant_grants_from_settings(settings)
    if grants is None:
        raise SettingsError("the scheduler issues tenant grants; set HORIZON_KEY_SERVICE and HORIZON_GRANT_KEY")
    engine = create_database_engine(settings)
    unit_of_work = UnitOfWork(engine)
    client = await connect(settings)
    kinds = starters(unit_of_work, client, grants)
    meter = metrics.get_meter("horizon.scheduler")
    started = meter.create_counter("horizon.scheduler.starts", description="Scheduled starts run")
    failed = meter.create_counter("horizon.scheduler.failures", description="Scheduled starts that raised")
    lag = {"seconds": 0.0}

    def observe_lag(_: CallbackOptions) -> list[Observation]:
        return [Observation(lag["seconds"])]

    meter.create_observable_gauge(
        "horizon.scheduler.lag", callbacks=[observe_lag], unit="s", description="Age of the oldest due start"
    )
    if stop is None:
        stop = asyncio.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):  # finish the tick, then stop
            with contextlib.suppress(NotImplementedError):  # Windows: Ctrl+C still stops it
                asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    logger.info("scheduler started")
    try:
        while not stop.is_set():
            full = False
            try:
                tick = await run_due(engine, kinds, while_closed=WHILE_CLOSED, stop=stop)  # on the database's clock
                full = tick.full
                started.add(tick.started)
                failed.add(tick.failed)
                lag["seconds"] = (await due_lag(engine)).total_seconds()
            except Exception:  # the database or Temporal is down: the next tick tries again
                logger.exception("scheduler tick failed")
            if full:  # more is due: no pause until the backlog is gone
                continue
            try:
                await asyncio.wait_for(stop.wait(), TICK_SECONDS)
            except TimeoutError:
                pass
    finally:
        await engine.dispose()


def main(argv: Sequence[str] | None = None) -> int:
    del argv
    try:
        settings = load_settings(local_database_role=API)
        if not settings.temporal_configured:
            raise SettingsError("invalid configuration: the scheduler needs Temporal; set HORIZON_TEMPORAL_ADDRESS")
        refuse_job_credentials(settings)  # secrets of other runtimes
        check_runtime(settings, needs_projections=False)  # it never runs as the ClickHouse administrator
    except SettingsError as exc:
        print(exc, file=sys.stderr)
        return 2
    telemetry = configure_telemetry(settings, role="scheduler")
    log_handlers = [telemetry.log_handler] if telemetry.log_handler is not None else []
    configure_logging(level=settings.log_level, environment=settings.environment, extra_handlers=log_handlers)
    try:
        asyncio.run(run_scheduler(settings))
    except Exception:
        logger.exception("scheduler failed")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
