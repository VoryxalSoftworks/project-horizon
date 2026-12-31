"""The scheduler (ADR-0020): starts tenants' scheduled workflows when they fall due.

    python -m horizon.entrypoints.scheduler

It runs the API's image under the API's identity (the `api_rt` role, the right to issue tenant grants), because a
start needs a grant for its own workflow id and only the API's identity may issue one. Every `TICK_SECONDS` it leases
the oldest due rows of `core.due_work` (`horizon.core.schedules.run_due`) and starts them through their kind's
starter, 16 at a time; while ticks come back full it does not pause. Several replicas can run: they take disjoint
rows (`SKIP LOCKED`).

It holds forecast runs to the caps of the environment (`HORIZON_LIMITS_*`), as the API does, and refuses to start
without them. A scheduled run whose tenant has no free place waits (issue #284).

It holds the API's database role, Temporal's credentials and the names of the keys, and refuses to start with any
other secret (`refuse_other_credentials`). After SIGTERM it finishes the starts in progress, at most 16 of
`START_TIMEOUT` each, and gives the other rows it leased back, so the pod's grace period is longer than that
(infra/helm/horizon). `READY_FILE` exists once it has used the grant key and a whole tick has worked: the pod's
readiness probe looks for it.

Metrics, which the alerts of infra/observability/alerts/scheduler.yaml read (docs/04-operations/scheduler.md):

- `horizon.scheduler.starts` and `horizon.scheduler.failures`: starts that worked, and that raised;
- `horizon.scheduler.lag`: seconds since the oldest row that is due fell due (`due_lag`);
- `horizon.scheduler.last_tick`: when a tick last worked, in Unix seconds. The others keep their last value while the
  database is down; this one stops advancing;
- `horizon.scheduler.stuck`: rows, by kind, whose start keeps failing (`stuck_work`).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import sys
import tempfile
import time
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from opentelemetry import metrics
from opentelemetry.metrics import CallbackOptions, Observation
from opentelemetry.sdk.metrics import MeterProvider
from temporalio.client import Client

from horizon.core.clickhouse import check_runtime
from horizon.core.database import create_database_engine
from horizon.core.db_roles import API
from horizon.core.grants import TenantGrants, tenant_grants_from_settings
from horizon.core.logging import configure_logging
from horizon.core.schedules import Starter, due_lag, run_due, stuck_work
from horizon.core.settings import ENV_PREFIX, Settings, SettingsError, load_settings, refuse_job_credentials
from horizon.core.telemetry import configure_telemetry
from horizon.core.temporal import connect
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows import grant_runs_purge, idempotency_purge, outbox_dispatch
from horizon.core.workflows.runs import START_RECORDS_POOL, StartedRuns
from horizon.modules.audit import api as audit
from horizon.modules.billing import api as billing
from horizon.modules.forecasting.application.run_places import caps_of
from horizon.modules.forecasting.application.schedules import start_scheduled_run
from horizon.modules.forecasting.domain.retention import RETENTION_KIND
from horizon.modules.forecasting.domain.run_places import RunCaps, RunPlace
from horizon.modules.forecasting.domain.run_retention import RUN_RETENTION_KIND
from horizon.modules.forecasting.domain.runs import RunManifest
from horizon.modules.forecasting.domain.schedules import SCHEDULE_KIND
from horizon.modules.forecasting.workflows.first_run import FirstRuns
from horizon.modules.forecasting.workflows.retention_starter import start_due_retention, start_due_run_retention
from horizon.modules.forecasting.workflows.starter import start_forecast_run
from horizon.modules.identity import api as identity
from horizon.modules.ingestion import api as ingestion
from horizon.modules.inventory.domain.automatic import START_KIND
from horizon.modules.inventory.workflows.automatic_starter import start_due_replenishment
from horizon.modules.notifications import api as notifications
from horizon.modules.planning import api as planning
from horizon.modules.sop import api as sop
from horizon.modules.suppliers import api as suppliers
from horizon.modules.tenancy import api as tenancy
from horizon.modules.trials import api as trials
from horizon.modules.webhooks import api as webhooks

logger = logging.getLogger("horizon.scheduler")

TICK_SECONDS = 30.0
READY_FILE = Path(tempfile.gettempdir()) / "horizon-scheduler-ready"  # /tmp in the pod, whose probe names it
# Secrets of the API that no start uses. The scheduler has a Secret of its own, not the API's.
_OTHER_CREDENTIALS = ("cache_url", "ch_key", "ch_url", "gateway_agent_ca_key", "s3_access_key", "s3_secret_key")


NO_RUNS = RunCaps(series_per_run=0, run_concurrency=0)


def starters(
    unit_of_work: UnitOfWork,
    client: Client,
    grants: TenantGrants,
    *,
    caps: RunCaps = NO_RUNS,
    start_records: UnitOfWork | None = None,
) -> dict[str, Starter]:
    """Each kind of due work and what starts it. Without `caps` no forecast run starts. `start_records` is the pool that
    records the started workflows: a forecast run starts while its transaction holds a connection of the main one."""
    runs = StartedRuns.in_postgres(start_records or unit_of_work)

    async def start_run(context: TenantContext, manifest: RunManifest, place: RunPlace, saved_by: str | None) -> None:
        await start_forecast_run(client, grants, runs, context, manifest, place, requested_by=saved_by)

    async def forecast_run(context: TenantContext, scope: str, due_at: datetime, now: datetime) -> datetime | None:
        return await start_scheduled_run(unit_of_work, start_run, context, scope, due_at, now, caps)

    async def daily_usage(context: TenantContext, item_id: str, due_at: datetime, now: datetime) -> datetime | None:
        del item_id  # a tenant has one daily usage row
        return await billing.start_due_usage(client, grants, runs, context, due_at, now)

    async def monthly_invoice(context: TenantContext, item_id: str, due_at: datetime, now: datetime) -> datetime | None:
        del item_id  # a tenant has one row, once it has billing terms
        return await billing.start_due_invoices(client, grants, runs, context, due_at, now)

    async def retention(context: TenantContext, item_id: str, due_at: datetime, now: datetime) -> datetime | None:
        del item_id  # a tenant has one retention row
        return await start_due_retention(client, grants, runs, context, due_at, now)

    async def run_retention(context: TenantContext, item_id: str, due_at: datetime, now: datetime) -> datetime | None:
        del item_id  # a tenant has one row
        return await start_due_run_retention(client, grants, runs, context, due_at, now)

    async def plan_retention(context: TenantContext, item_id: str, due_at: datetime, now: datetime) -> datetime | None:
        del item_id  # a tenant has one row
        return await planning.start_due_plan_retention(client, grants, runs, context, due_at, now)

    async def plan_freeze(context: TenantContext, item_id: str, due_at: datetime, now: datetime) -> datetime | None:
        return await planning.start_due_freeze(client, grants, runs, unit_of_work, context, item_id, due_at, now)

    async def plan_accuracy(context: TenantContext, item_id: str, due_at: datetime, now: datetime) -> datetime | None:
        del item_id  # a tenant has one row
        return await planning.start_due_accuracy(client, grants, runs, context, due_at, now)

    async def review_deadline(context: TenantContext, item_id: str, due_at: datetime, now: datetime) -> datetime | None:
        del due_at  # the starter reads the deadline
        return await planning.remind_of_review(unit_of_work, context, item_id, now)

    async def sop_deadline(context: TenantContext, item_id: str, due_at: datetime, now: datetime) -> datetime | None:
        del due_at  # the starter reads the deadline
        return await sop.remind(unit_of_work, context, item_id, now)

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

    async def members_sync(context: TenantContext, item_id: str, due_at: datetime, now: datetime) -> datetime | None:
        del item_id  # a tenant has one row
        return await tenancy.start_due_members_sync(client, grants, runs, context, due_at, now)

    async def clickhouse_users(context: TenantContext, item_id: str, due_at: datetime, now: datetime) -> None:
        del item_id, due_at, now  # a tenant has one row, which goes with the start
        queue = billing.BILLING_TASK_QUEUE  # the light worker that reaches ClickHouse and holds its key
        await tenancy.start_due_clickhouse_users(client, grants, runs, context, task_queue=queue)

    async def support_keys(context: TenantContext, item_id: str, due_at: datetime, now: datetime) -> None:
        del due_at, now  # an access has one row, which goes with the start
        queue = billing.BILLING_TASK_QUEUE  # as above: a light worker that reaches ClickHouse
        await tenancy.start_due_support_keys(client, grants, runs, context, item_id, task_queue=queue)

    async def scim_apply(context: TenantContext, item_id: str, due_at: datetime, now: datetime) -> datetime | None:
        del due_at  # the starter reads what is due
        return await tenancy.start_due_scim(client, grants, runs, unit_of_work, context, item_id, now)

    async def erased_records(context: TenantContext, item_id: str, due_at: datetime, now: datetime) -> datetime | None:
        del item_id, due_at  # one row a tenant; the function goes by the database's clock
        return await tenancy.expire_erased_records(unit_of_work, context, now)

    async def sso_reminder(context: TenantContext, item_id: str, due_at: datetime, now: datetime) -> datetime | None:
        del due_at  # it reads what ends
        return await tenancy.remind_of_sso(unit_of_work, context, item_id, now)

    async def scim_key_reminder(
        context: TenantContext, item_id: str, due_at: datetime, now: datetime
    ) -> datetime | None:
        del due_at  # it reads what ends
        return await identity.remind_of_scim_keys(unit_of_work, context, item_id, now)

    async def support_access(context: TenantContext, item_id: str, due_at: datetime, now: datetime) -> datetime | None:
        del due_at, now  # an access ends by the database's clock
        return await tenancy.lapse_support_access(unit_of_work, context, item_id)

    async def purchases(context: TenantContext, item_id: str, due_at: datetime, now: datetime) -> datetime | None:
        del due_at  # the starter reads what is wanted
        return await start_due_replenishment(client, grants, runs, unit_of_work, context, item_id, now)

    async def supplier_access(context: TenantContext, item_id: str, due_at: datetime, now: datetime) -> datetime | None:
        del due_at  # the starter reads what is due
        return await suppliers.start_due_access(client, grants, runs, unit_of_work, context, item_id, now)

    async def supplier_copies(context: TenantContext, item_id: str, due_at: datetime, now: datetime) -> datetime | None:
        del due_at  # likewise
        return await suppliers.start_due_copies(client, grants, runs, unit_of_work, context, item_id, now)

    uploads = ingestion.TemporalStarter(client, grants, runs)
    sample_files = trials.TemporalSampleFiles(client, grants, runs)
    first_runs = FirstRuns(unit_of_work, client, grants, runs, caps)

    async def sample_load(context: TenantContext, item_id: str, due_at: datetime, now: datetime) -> datetime | None:
        del item_id, due_at  # one row a tenant; each step reads what the tenant has
        return await trials.advance_sample(unit_of_work, uploads, sample_files, first_runs, context, now)

    return {
        SCHEDULE_KIND: forecast_run,
        billing.DAILY_KIND: daily_usage,
        billing.INVOICE_KIND: monthly_invoice,
        audit.AUDIT_KIND: daily_audit,
        RETENTION_KIND: retention,
        RUN_RETENTION_KIND: run_retention,
        planning.PLAN_RETENTION_KIND: plan_retention,
        planning.FREEZE_KIND: plan_freeze,
        planning.ACCURACY_KIND: plan_accuracy,
        planning.REVIEW_KIND: review_deadline,
        sop.SOP_DEADLINE_KIND: sop_deadline,
        notifications.MAIL_KIND: notification_mail,
        webhooks.WEBHOOK_KIND: webhook_delivery,
        tenancy.SYNC_KIND: members_sync,
        tenancy.USERS_KIND: clickhouse_users,
        tenancy.SCIM_KIND: scim_apply,
        tenancy.ERASED_RECORDS_KIND: erased_records,
        tenancy.REMINDER_KIND: sso_reminder,
        identity.REMINDER_KIND: scim_key_reminder,
        tenancy.SUPPORT_KIND: support_access,
        tenancy.KEYS_KIND: support_keys,
        trials.SAMPLE_KIND: sample_load,
        START_KIND: purchases,
        suppliers.ACCESS_KIND: supplier_access,
        suppliers.COPIES_KIND: supplier_copies,
        idempotency_purge.KIND: idempotency_purge.purge_starter(unit_of_work, client, grants),
        grant_runs_purge.KIND: grant_runs_purge.purge_starter(unit_of_work, client, grants),
        outbox_dispatch.KIND: outbox_dispatch.dispatch_starter(unit_of_work, client, grants),
    }


# Work that goes on while a tenant is not active: a closed one's log is sealed and checked until it is erased, and gets
# the end of a support access; what an erased one keeps is deleted when its time is over. All other work waits, also of
# a kind added later.
WHILE_CLOSED = frozenset({audit.AUDIT_KIND, tenancy.ERASED_RECORDS_KIND, tenancy.SUPPORT_KIND})


def refuse_other_credentials(settings: Settings) -> None:
    """Refuse, outside the local environments, any secret that starting work does not need."""
    refuse_job_credentials(settings)  # secrets of other runtimes
    check_runtime(settings, needs_projections=False)  # it never runs as the ClickHouse administrator
    held = [f"{ENV_PREFIX}{name.upper()}" for name in _OTHER_CREDENTIALS if getattr(settings, name) is not None]
    if held and not settings.is_local:
        raise SettingsError(f"the scheduler has no use for {', '.join(held)}; give it a Secret of its own")


async def run_scheduler(settings: Settings, stop: asyncio.Event | None = None) -> None:
    READY_FILE.unlink(missing_ok=True)  # a container that restarts finds the /tmp of the one before
    if stop is None:
        stop = asyncio.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):  # finish the tick, then stop; heard also while it connects
            with contextlib.suppress(NotImplementedError):  # Windows: Ctrl+C still stops it
                asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    grants = tenant_grants_from_settings(settings)
    if grants is None:
        raise SettingsError("the scheduler issues tenant grants; set HORIZON_KEY_SERVICE and HORIZON_GRANT_KEY")
    caps = caps_of(settings.limits)
    engine = create_database_engine(settings)
    records = create_database_engine(settings.model_copy(update=START_RECORDS_POOL))
    unit_of_work = UnitOfWork(engine)
    client = await connect(settings)
    kinds = starters(unit_of_work, client, grants, caps=caps, start_records=UnitOfWork(records))
    meter = metrics.get_meter("horizon.scheduler")
    started = meter.create_counter("horizon.scheduler.starts", description="Scheduled starts run")
    failed = meter.create_counter("horizon.scheduler.failures", description="Scheduled starts that raised")
    started.add(0)
    failed.add(0)
    lag = 0.0
    last_tick: float | None = None
    stuck: dict[str, int] = {}

    def observe_lag(_: CallbackOptions) -> list[Observation]:
        return [Observation(lag)]

    def observe_last_tick(_: CallbackOptions) -> list[Observation]:
        return [] if last_tick is None else [Observation(last_tick)]

    def observe_stuck(_: CallbackOptions) -> list[Observation]:
        return [Observation(stuck.get(kind, 0), {"kind": kind}) for kind in kinds]

    meter.create_observable_gauge(
        "horizon.scheduler.lag", callbacks=[observe_lag], unit="s", description="Age of the oldest due start"
    )
    meter.create_observable_gauge(
        "horizon.scheduler.last_tick", callbacks=[observe_last_tick], unit="s", description="When a tick last worked"
    )
    meter.create_observable_gauge(
        "horizon.scheduler.stuck", callbacks=[observe_stuck], description="Due starts that keep failing"
    )
    logger.info("scheduler started")
    try:
        await grants.check_issuing()  # a tick with nothing due would not notice a wrong grant key
        provider = metrics.get_meter_provider()
        if isinstance(provider, MeterProvider):  # each counter leaves at 0 first, so its first failure is an increase
            await asyncio.to_thread(provider.force_flush)
        while not stop.is_set():
            full = False
            try:
                tick = await run_due(engine, kinds, while_closed=WHILE_CLOSED, stop=stop)  # on the database's clock
                full = tick.full
                started.add(tick.started)
                failed.add(tick.failed)
                if stop.is_set():  # its metrics end with it: nothing more to ask the database
                    break
                lag = (await due_lag(engine)).total_seconds()
                stuck = await stuck_work(engine, while_closed=WHILE_CLOSED)
                last_tick = time.time()
                READY_FILE.touch()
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
        await records.dispose()


def main(argv: Sequence[str] | None = None) -> int:
    del argv
    try:
        settings = load_settings(local_database_role=API)
        if not settings.temporal_configured:
            raise SettingsError("invalid configuration: the scheduler needs Temporal; set HORIZON_TEMPORAL_ADDRESS")
        refuse_other_credentials(settings)
        settings.limits  # noqa: B018 - it holds forecast runs to the caps: refuse to start without them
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
