"""Entrypoint of the `worker` runtime role: runs the Temporal workflows and activities of one task queue.

`python -m horizon.entrypoints.worker [--task-queue NAME]`. SIGTERM or SIGINT stops polling for new work
and gives running activities `HORIZON_WORKER_SHUTDOWN_SECONDS` to finish, so a rollout never cuts one off;
Temporal retries any that don't. The process refuses to start without Temporal settings, and outside the local
environments with a credential that is not its queue's (`refuse_other_credentials`). `ready_file` exists once it has
used the grant key, reached Temporal and run a query as its database role: the readiness probe looks for it. A queue may
need more (`Registration.prepare`): until it is there, its worker takes no work.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import signal
import sys
import tempfile
from collections.abc import Awaitable, Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, timedelta
from functools import partial
from pathlib import Path
from typing import Any, Protocol
from uuid import UUID

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from temporalio.worker import Worker

from horizon.core.clickhouse import ClickHouse, Serving, TenantIdentities, check_runtime
from horizon.core.database import create_database_engine
from horizon.core.db_roles import AUDITOR, IDENTITY, WORKER
from horizon.core.grants import tenant_grants_from_settings
from horizon.core.logging import configure_logging
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.settings import (
    ENV_PREFIX,
    Settings,
    SettingsError,
    load_settings,
    refuse_job_credentials,
    require_lake_keys,
)
from horizon.core.telemetry import configure_telemetry
from horizon.core.temporal import build_runtime, connect, tenant_keys
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows import grant_runs_purge
from horizon.core.workflows.codec import TenantKeys
from horizon.core.workflows.conventions import DEFAULT_TASK_QUEUE
from horizon.core.workflows.idempotency_purge import IdempotencyPurgeWorkflow, purge_activities
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.outbox_dispatch import OutboxDispatchWorkflow, dispatch_activities
from horizon.core.workflows.runs import GrantRuns
from horizon.core.workflows.sample import SampleWorkflow, greet
from horizon.modules.audit import api as audit
from horizon.modules.billing import api as billing
from horizon.modules.ingestion import api as ingestion
from horizon.modules.inventory.application import automatic  # not its `api`, which needs the ml group
from horizon.modules.notifications import api as notifications
from horizon.modules.planning import api as planning
from horizon.modules.suppliers import api as suppliers
from horizon.modules.tenancy import api as tenancy
from horizon.modules.trials import api as trials
from horizon.modules.webhooks import api as webhooks

logger = logging.getLogger("horizon.worker")

IDENTITY_TIMEOUT = 10.0  # seconds per call to the identity provider's admin API
MAILS_AT_ONCE = 10  # per process, each of another tenant: a tenant sends one mail at a time
COUNTS_AT_ONCE = 10  # per process: a tenant starts three, and listing a large tenant's lake takes a minute
WEBHOOKS_AT_ONCE = 50  # likewise: each request waits for a customer's server, for 10 seconds at most

READY_AFTER_SECONDS = 3.0  # a worker that Temporal refuses, its namespace say, has ended by then
READY_RETRY_SECONDS = 5.0  # between looks at a database that does not answer yet
PREPARE_RETRY_SECONDS = 30.0  # between looks for what a queue needs: one may download a model's weights again
# Secrets that no worker uses: the api's and the gateway's.
_NEVER_A_WORKERS = ("cache_url", "gateway_agent_ca_key", "plan_key")
_LAKE_CREDENTIALS = ("s3_access_key", "s3_secret_key")
_CLICKHOUSE_CREDENTIALS = ("ch_url", "ch_key")

# Every activity verifies a signed tenant grant: without the key to check it, the worker runs nothing.
_NO_GRANTS = "invalid configuration: the worker verifies tenant grants; set HORIZON_KEY_SERVICE and HORIZON_GRANT_KEY"


@dataclass(frozen=True)
class Resources:
    """What activities that touch tenant data get from the worker: the database as `worker_rt`, through the
    unit of work, and the lake with the worker's credentials."""

    unit_of_work: UnitOfWork
    lake: ObjectStorage | None  # None for a queue that opens none (`Registration.uses_lake`)
    code_version: str = "unknown"  # the commit the image was built from (settings.commit)
    # ClickHouse and the tenants' identities there, where it is configured (HORIZON_CH_*): runs are projected.
    clickhouse: ClickHouse | None = None
    identities: TenantIdentities | None = None
    model_cache: Path | None = None  # pretrained models' weights (HORIZON_MODEL_CACHE_DIR); None: the default
    audit_lock_days: int | None = None  # how long an audit digest is locked; None: as long as the log keeps its day
    object_retention: bool = True  # whether the store locks and versions single objects (not on OCI)
    # The identity provider's admin API, on the identity worker only (ADR-0023).
    members: tenancy.SsoDirectory | None = None
    # The accounts of suppliers' people, in a realm of their own; None where nobody of a supplier can be invited.
    supplier_accounts: suppliers.SupplierAccounts | None = None
    # The mail server and the web app its mail links to, on the notifications worker only.
    mailer: notifications.Mailer | None = None
    web_url: str | None = None
    # The tenants' keys, on the webhooks worker, for the signing secrets, and on the identity worker, for the client
    # secrets of tenants' identity providers; and what sends, on the webhooks worker only.
    tenant_keys: TenantKeys | None = None
    webhook_sender: webhooks.Sender | None = None
    sample_data: Path | None = None  # the files of a trial's sample data (HORIZON_SAMPLE_DATA_DIR), on the ingest queue
    pretrained_models: bool = False  # whether every forecast run has them (HORIZON_PRETRAINED_MODELS)

    @property
    def storage(self) -> ObjectStorage:
        if self.lake is None:
            raise RuntimeError("this queue's worker opens no lake (Registration.uses_lake)")
        return self.lake


@dataclass(frozen=True)
class Registration:
    workflows: Sequence[type]
    activities: Sequence[Callable[..., Any]] = ()
    # Activities built around the worker's resources; a queue without them opens no lake or ClickHouse client.
    activity_factories: Sequence[Callable[[Resources], Sequence[Callable[..., Any]]]] = ()
    # The most activities one process runs at once, below HORIZON_WORKER_MAX_CONCURRENT_ACTIVITIES, for a queue
    # whose activities are heavy. The rest wait in Temporal, where no timeout of an attempt runs.
    max_concurrent_activities: int | None = None
    # The PostgreSQL role of the queue's worker, which also picks its lake identity. Locally the settings take it
    # from here; deployed, the worker's own credentials decide.
    database_role: str = WORKER
    uses_lake: bool = True
    # Whether the queue's worker may hold ClickHouse's address and key.
    uses_clickhouse: bool = True
    # Whether the queue's worker holds the realm's members client, which no other runtime may (ADR-0023).
    manages_members: bool = False
    # Whether the queue's worker sends mail: only it may hold the mail server's password.
    sends_mail: bool = False
    # Whether the queue's worker calls addresses that customers chose. Its deployment alone may reach all of the
    # internet, and it gets nothing else to reach (08 §9.2).
    sends_webhooks: bool = False
    # What the queue's work needs before its worker takes any: whether it is there. Asked again until it is.
    prepare: Callable[[Resources], Awaitable[bool]] | None = None


def _outbox_activities(resources: Resources) -> Sequence[Callable[..., Any]]:
    """The dispatcher's, with every consumer of outbox events: modules add theirs here as they gain them."""
    work = resources.unit_of_work
    consumers = [*notifications.consumers(work), *webhooks.consumers(work), *automatic.consumers(work)]
    return dispatch_activities(work, consumers)


def _billing_activities(resources: Resources) -> Sequence[Callable[..., Any]]:
    """The billing queue's activities, with the lake and, where ClickHouse is configured, forecasting's active series
    count and the reads of storage."""
    # Imported when this queue is served only: forecasting's code loads only where one of its queues needs it.
    from horizon.modules.forecasting.application.usage import active_series  # noqa: PLC0415 - no ml: see the module

    clickhouse, identities = resources.clickhouse, resources.identities
    if clickhouse is None or identities is None:
        return billing.worker_activities(resources.unit_of_work, None, lake=resources.lake)

    async def count(context: TenantContext, day: date) -> int:
        return await active_series(resources.unit_of_work, clickhouse, identities, context, day)

    serving = Serving(clickhouse, identities)
    return billing.worker_activities(resources.unit_of_work, count, lake=resources.lake, serving=serving)


def _clickhouse_users_activities(resources: Resources) -> Sequence[Callable[..., Any]]:
    return tenancy.clickhouse_users_activities(resources.unit_of_work, resources.clickhouse, resources.identities)


def _support_keys_activities(resources: Resources) -> Sequence[Callable[..., Any]]:
    return tenancy.support_keys_activities(resources.unit_of_work, resources.clickhouse)


def _audit_activities(resources: Resources) -> Sequence[Callable[..., Any]]:
    digests = audit.DigestStore(
        resources.storage, lock_days=resources.audit_lock_days, versioned=resources.object_retention
    )
    return audit.worker_activities(resources.unit_of_work, digests)


def _identity_activities(resources: Resources) -> Sequence[Callable[..., Any]]:
    if resources.members is None or resources.tenant_keys is None:
        raise RuntimeError(
            "the identity worker needs the realm's members client and the tenants' keys (Registration.manages_members)"
        )
    work, members = resources.unit_of_work, resources.members
    sso = tenancy.SsoWorker(work, members, tenancy.txt_records, resources.tenant_keys)
    return [
        *tenancy.member_activities(work, members),
        *tenancy.members_sync_activities(work, members),
        *tenancy.sso_activities(sso),
        *tenancy.scim_activities(work, members),
        *suppliers.account_activities(work, resources.supplier_accounts),
    ]


def _mail_activities(resources: Resources) -> Sequence[Callable[..., Any]]:
    if resources.mailer is None or resources.web_url is None:
        raise RuntimeError("the notifications worker needs the mail server (Registration.sends_mail)")
    return notifications.mail_activities(resources.unit_of_work, resources.mailer, resources.web_url)


def _webhook_activities(resources: Resources) -> Sequence[Callable[..., Any]]:
    if resources.tenant_keys is None or resources.webhook_sender is None:
        raise RuntimeError("the webhooks worker needs the tenants' keys (Registration.sends_webhooks)")
    return webhooks.delivery_activities(resources.unit_of_work, resources.tenant_keys, resources.webhook_sender)


# Task queue → what its workers run. Modules add their workflows here as they gain them.
REGISTRY: dict[str, Registration] = {
    DEFAULT_TASK_QUEUE: Registration(
        workflows=[
            SampleWorkflow,
            IdempotencyPurgeWorkflow,
            grant_runs_purge.GrantRunsPurgeWorkflow,
            OutboxDispatchWorkflow,
        ],
        activities=[greet],
        activity_factories=[
            lambda resources: purge_activities(resources.unit_of_work),
            lambda resources: grant_runs_purge.purge_activities(resources.unit_of_work),
            _outbox_activities,
        ],
        uses_lake=False,
        uses_clickhouse=False,
    ),
    billing.BILLING_TASK_QUEUE: Registration(
        # And the ClickHouse users of a new tenant (ADR-0031): this worker holds the key of their passwords anyway, and
        # its queue is never full of loads. For that reason also the opening of a support access's numbers (ADR-0034).
        workflows=[*billing.WORKFLOWS, tenancy.ClickHouseUsersWorkflow, tenancy.SupportKeysWorkflow],
        activity_factories=[_billing_activities, _clickhouse_users_activities, _support_keys_activities],
        max_concurrent_activities=COUNTS_AT_ONCE,
    ),
    # The audit worker (08 §10): a process of its own, as `audit_rt` and with the audit bucket's identity.
    audit.AUDIT_TASK_QUEUE: Registration(
        workflows=audit.WORKFLOWS,
        activity_factories=[_audit_activities],
        database_role=AUDITOR,
        uses_clickhouse=False,
    ),
    # The identity worker (ADR-0023): a process of its own, as `identity_rt` and with the realm's members client.
    tenancy.IDENTITY_TASK_QUEUE: Registration(
        workflows=[*tenancy.WORKFLOWS, suppliers.SupplierAccessWorkflow],
        activity_factories=[_identity_activities],
        database_role=IDENTITY,
        uses_lake=False,
        uses_clickhouse=False,
        manages_members=True,
    ),
    # The notifications worker (08 §9.1): a process of its own, which alone holds the mail server's password.
    notifications.NOTIFICATIONS_TASK_QUEUE: Registration(
        workflows=notifications.WORKFLOWS,
        activity_factories=[_mail_activities],
        max_concurrent_activities=MAILS_AT_ONCE,
        uses_lake=False,
        uses_clickhouse=False,
        sends_mail=True,
    ),
    # The webhooks worker (08 §9.2): a process of its own, which calls addresses that customers chose.
    webhooks.WEBHOOKS_TASK_QUEUE: Registration(
        workflows=webhooks.WORKFLOWS,
        activity_factories=[_webhook_activities],
        max_concurrent_activities=WEBHOOKS_AT_ONCE,
        uses_lake=False,
        uses_clickhouse=False,
        sends_webhooks=True,
    ),
    ingestion.INGEST_TASK_QUEUE: Registration(
        workflows=[*ingestion.WORKFLOWS, *trials.WORKFLOWS],
        activity_factories=[ingestion.worker_activities, trials.worker_activities],
        max_concurrent_activities=ingestion.MAX_CONCURRENT_FILES,
    ),
}

# Queues whose code needs the `ml` dependency group: imported only by a worker that serves them, so a worker
# image without the group still runs the others.
FORECAST_TASK_QUEUE = "horizon-forecast"
FORECAST_COMPUTE_QUEUE = "horizon-forecast-compute"
FORECAST_EXPORT_QUEUE = "horizon-forecast-export"
EXPORTS_AT_ONCE = 2  # exports per process (02-data-platform §4.5): they never take the workers runs need
PROJECTION_QUEUE = "horizon-projection-load"


def _forecast() -> Registration:
    from horizon.modules.forecasting import api as forecasting  # noqa: PLC0415 - needs the ml group
    from horizon.modules.inventory import api as inventory  # noqa: PLC0415 - as above

    return Registration(
        workflows=(*forecasting.WORKFLOWS, inventory.PolicySimulationWorkflow),
        activity_factories=[forecasting.worker_activities, inventory.simulation_activities],
    )


def _forecast_compute() -> Registration:
    from horizon.modules.forecasting import api as forecasting  # noqa: PLC0415 - needs the ml group
    from horizon.modules.inventory import api as inventory  # noqa: PLC0415 - needs the ml group

    # One run holds a tenant's panel in memory: one compute at a time per process, or the segments of one run, or one
    # policy simulation.
    return Registration(
        workflows=(),
        activity_factories=[forecasting.compute_activities, inventory.compute_activities],
        max_concurrent_activities=1,
        prepare=forecasting.compute_ready,
    )


def _export_activities(resources: Resources) -> Sequence[Callable[..., Any]]:
    """Forecasting's exports, with inventory's lines of a purchase release, and planning's rows of a plan version where
    ClickHouse is configured."""
    from horizon.modules.forecasting import api as forecasting  # noqa: PLC0415 - needs the ml group
    from horizon.modules.inventory import api as inventory  # noqa: PLC0415 - as above

    lines = partial(inventory.read_release_rows, resources.unit_of_work)
    if resources.clickhouse is None or resources.identities is None:
        return forecasting.export_activities(resources, None, lines)
    rows = partial(planning.read_plan_rows, resources.unit_of_work, resources.clickhouse, resources.identities)
    return forecasting.export_activities(resources, rows, lines)


def _forecast_export() -> Registration:
    from horizon.modules.forecasting import api as forecasting  # noqa: PLC0415 - needs the ml group

    return Registration(
        workflows=forecasting.EXPORT_WORKFLOWS,
        activity_factories=[_export_activities],
        max_concurrent_activities=EXPORTS_AT_ONCE,
    )


def _grid_activities(resources: Resources) -> Sequence[Callable[..., Any]]:
    """The load of a plan version for the grid: planning's, with forecasting's load of the run."""
    from horizon.modules.forecasting import api as forecasting  # noqa: PLC0415 - needs the ml group

    if resources.clickhouse is None or resources.identities is None:
        raise RuntimeError("the projection queue needs ClickHouse: set HORIZON_CH_URL and HORIZON_CH_KEY")

    async def snapshot_of_run(unit_of_work: UnitOfWork, context: TenantContext, run_id: UUID) -> UUID:
        return (await forecasting.get_run(unit_of_work, context, run_id)).snapshot_id

    made = planning.GridActivities(
        resources.unit_of_work,
        resources.storage,
        resources.clickhouse,
        resources.identities,
        forecasting.load_grid_series,
        forecasting.load_grid_history,
        snapshot_of_run,
    )
    return (made.load, made.apply_edits, made.expire, made.freeze, made.measure)


def _projection() -> Registration:
    from horizon.modules.forecasting import api as forecasting  # noqa: PLC0415 - needs the ml group
    from horizon.modules.inventory import api as inventory  # noqa: PLC0415 - as above

    # Loads into ClickHouse: a few at a time per process (02-data-platform §4.5).
    return Registration(
        workflows=(
            *forecasting.PROJECTION_WORKFLOWS,
            *planning.GRID_WORKFLOWS,
            inventory.ReplenishmentWorkflow,
            suppliers.SupplierCopiesWorkflow,
        ),
        activity_factories=[
            forecasting.projection_activities,
            ingestion.projection_activities,
            _grid_activities,
            inventory.replenishment_activities,
            suppliers.copy_activities,
        ],
        max_concurrent_activities=forecasting.LOADS_AT_ONCE,
    )


LAZY_REGISTRY: dict[str, Callable[[], Registration]] = {
    FORECAST_TASK_QUEUE: _forecast,
    FORECAST_COMPUTE_QUEUE: _forecast_compute,
    FORECAST_EXPORT_QUEUE: _forecast_export,
    PROJECTION_QUEUE: _projection,
}


def registration_of(task_queue: str) -> Registration:
    return REGISTRY[task_queue] if task_queue in REGISTRY else LAZY_REGISTRY[task_queue]()


def refuse_other_credentials(settings: Settings, task_queue: str) -> None:
    """Refuse, outside the local environments, any credential that is not the queue's: each worker has a Secret of its
    own (docs/04-operations/workers.md), and one pointed at another's stops here. Names the variables, never a value."""
    registration = registration_of(task_queue)
    # The run workflow publishes after the projection load, and the load needs ClickHouse.
    check_runtime(settings, needs_projections=task_queue in {FORECAST_TASK_QUEUE, PROJECTION_QUEUE})
    refuse_job_credentials(  # secrets of other runtimes
        settings, manages_members=registration.manages_members, sends_mail=registration.sends_mail
    )
    require_lake_keys(settings)
    if settings.is_local:
        return
    foreign = [*_NEVER_A_WORKERS]
    if not registration.uses_lake:
        foreign += _LAKE_CREDENTIALS
    if not registration.uses_clickhouse:
        foreign += _CLICKHOUSE_CREDENTIALS
    held = [f"{ENV_PREFIX}{name.upper()}" for name in foreign if getattr(settings, name) is not None]
    if held:
        raise SettingsError(f"the worker of {task_queue} has no use for {', '.join(held)}; give it a Secret of its own")
    if settings.pg_user != registration.database_role:
        raise SettingsError(
            f"the worker of {task_queue} connects as {registration.database_role}; {ENV_PREFIX}PG_USER is not that role"
        )


def ready_file(task_queue: str) -> Path:
    """In /tmp, which the containers of a pod share: a name for each queue. The chart's probe names it."""
    return Path(tempfile.gettempdir()) / f"horizon-worker-ready-{task_queue}"


async def _say_ready(engine: AsyncEngine, ready: Path) -> None:
    """Make the ready file once the worker has run for a moment and a query has worked. Until then the worker runs, and
    its activities retry."""
    await asyncio.sleep(READY_AFTER_SECONDS)
    while True:
        try:
            async with engine.connect() as connection:
                await connection.execute(text("SELECT 1"))
        except Exception as exc:  # the type only: a driver's message may name the server and the user
            logger.warning("not ready: the database does not answer", extra={"error": type(exc).__name__})
            await asyncio.sleep(READY_RETRY_SECONDS)
        else:
            ready.touch()
            return


async def _wait_or_stop(stop: asyncio.Event, seconds: float) -> None:
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), seconds)


async def _prepared(prepare: Callable[[Resources], Awaitable[bool]], resources: Resources, stop: asyncio.Event) -> bool:
    """Wait until what the queue needs is there. False when the process is asked to stop first."""
    while not stop.is_set():
        if await prepare(resources):
            return not stop.is_set()
        await _wait_or_stop(stop, PREPARE_RETRY_SECONDS)
    return False


class _Runnable(Protocol):
    async def run(self) -> None: ...
    async def shutdown(self) -> None: ...


async def serve(worker: _Runnable, stop: asyncio.Event) -> None:
    """Run until `stop` is set, then shut down gracefully. A worker that fails ends the process."""
    running = asyncio.create_task(worker.run())
    stopping = asyncio.create_task(stop.wait())
    done, _ = await asyncio.wait({running, stopping}, return_when=asyncio.FIRST_COMPLETED)
    if running in done:
        stopping.cancel()
        running.result()  # raises the worker's error
        return
    logger.info("stopping: no new work, finishing running activities")
    await worker.shutdown()
    await running
    logger.info("stopped")


def _stop_on_signals(stop: asyncio.Event) -> None:
    """The first SIGTERM or SIGINT starts the graceful stop; a second one gets the default behaviour back,
    so Ctrl+C twice exits without waiting for the drain."""
    loop = asyncio.get_running_loop()

    def first(sig: signal.Signals) -> None:
        stop.set()
        try:
            loop.remove_signal_handler(sig)
        except NotImplementedError:
            pass
        signal.signal(sig, signal.SIG_DFL if sig is signal.SIGTERM else signal.default_int_handler)

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, first, sig)
        except NotImplementedError:  # Windows event loops
            signal.signal(sig, lambda signum, _frame: loop.call_soon_threadsafe(first, signal.Signals(signum)))


async def run_worker(settings: Settings, task_queue: str) -> None:
    registration = registration_of(task_queue)
    refuse_other_credentials(settings, task_queue)  # checked in main too; kept here for callers that skip it
    if registration.sends_mail and not settings.mail_configured:
        raise SettingsError(
            "invalid configuration: the notifications worker sends mail; "
            "set HORIZON_SMTP_HOST, HORIZON_SMTP_FROM and HORIZON_WEB_URL"
        )
    grants = tenant_grants_from_settings(settings)
    if grants is None:  # checked in main too; kept here for callers that skip it
        raise SettingsError(_NO_GRANTS)
    await grants.check_key()  # a missing or forbidden grant key stops the worker here, not in every activity
    client = await connect(settings, runtime=build_runtime(settings))
    activities = list(registration.activities)
    slots = settings.worker_max_concurrent_activities
    if registration.max_concurrent_activities is not None:
        slots = min(slots, registration.max_concurrent_activities)
    # Every worker opens the database: each grant's first activity records the run chain it drives (runs.py).
    unit_of_work = UnitOfWork(create_database_engine(settings))
    resources: Resources | None = None
    http = httpx.AsyncClient(timeout=IDENTITY_TIMEOUT) if registration.manages_members else None
    if registration.activity_factories:
        projected = settings.clickhouse_configured and registration.uses_clickhouse
        resources = Resources(
            unit_of_work,
            ObjectStorage.from_settings(settings) if registration.uses_lake else None,
            settings.commit,
            ClickHouse.from_settings(settings) if projected else None,
            TenantIdentities.from_settings(settings) if projected else None,
            settings.model_cache_dir,
            settings.audit_lock_days,
            settings.object_retention,
            None if http is None else tenancy.KeycloakSso.for_members(settings, http),
            None
            if http is None or settings.keycloak_supplier_accounts_secret is None
            else tenancy.KeycloakOrganizations.for_suppliers(settings, http),
            notifications.SmtpMailer.from_settings(settings) if registration.sends_mail else None,
            settings.web_url if registration.sends_mail else None,
            tenant_keys(settings) if registration.sends_webhooks or registration.manages_members else None,
            webhooks.HttpsSender() if registration.sends_webhooks else None,
            settings.sample_data_dir,
            settings.runs_pretrained_models,
        )
        for factory in registration.activity_factories:
            activities.extend(factory(resources))
    try:
        stop = asyncio.Event()
        _stop_on_signals(stop)
        if registration.prepare is not None and resources is not None:
            if not await _prepared(registration.prepare, resources, stop):
                logger.info("stopped before taking work")
                return
        # Plain `def` activities (CPU-heavy or blocking work) run here, one thread per activity slot.
        with ThreadPoolExecutor(max_workers=slots) as executor:
            worker = Worker(
                client,
                task_queue=task_queue,
                workflows=registration.workflows,
                activities=activities,
                activity_executor=executor,
                interceptors=[TenantGrantInterceptor(grants, GrantRuns.in_postgres(unit_of_work))],
                graceful_shutdown_timeout=timedelta(seconds=settings.worker_shutdown_seconds),
                max_concurrent_activities=slots,
                max_concurrent_workflow_tasks=settings.worker_max_concurrent_workflow_tasks,
            )
            logger.info("worker started", extra={"task_queue": task_queue, "namespace": settings.temporal_namespace})
            saying = asyncio.create_task(_say_ready(unit_of_work.engine, ready_file(task_queue)))
            try:
                await serve(worker, stop)
            finally:
                saying.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await saying
    finally:
        await unit_of_work.engine.dispose()
        if http is not None:
            await http.aclose()
        if resources is not None:
            if resources.lake is not None:
                resources.lake.close()
            if resources.clickhouse is not None:
                await resources.clickhouse.aclose()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="horizon.entrypoints.worker")
    parser.add_argument("--task-queue", default=DEFAULT_TASK_QUEUE, choices=sorted([*REGISTRY, *LAZY_REGISTRY]))
    args = parser.parse_args(argv)
    ready = ready_file(args.task_queue)
    ready.unlink(missing_ok=True)  # a container that restarts finds the /tmp of one that was killed
    try:
        role = REGISTRY[args.task_queue].database_role if args.task_queue in REGISTRY else WORKER
        settings = load_settings(local_database_role=role)
        if not settings.temporal_configured:
            raise SettingsError("invalid configuration: the worker needs Temporal; set HORIZON_TEMPORAL_ADDRESS")
        if tenant_grants_from_settings(settings) is None:
            raise SettingsError(_NO_GRANTS)
        refuse_other_credentials(settings, args.task_queue)
    except SettingsError as exc:
        print(exc, file=sys.stderr)
        return 2
    telemetry = configure_telemetry(settings, role="worker")
    log_handlers = [telemetry.log_handler] if telemetry.log_handler is not None else []
    configure_logging(level=settings.log_level, environment=settings.environment, extra_handlers=log_handlers)
    try:
        asyncio.run(run_worker(settings, args.task_queue))
    except Exception:  # unreachable server, failed worker: one JSON line, then the orchestrator restarts the pod
        logger.exception("worker failed")
        return 1
    finally:
        ready.unlink(missing_ok=True)  # not ready while the next one starts
    return 0


if __name__ == "__main__":
    sys.exit(main())
