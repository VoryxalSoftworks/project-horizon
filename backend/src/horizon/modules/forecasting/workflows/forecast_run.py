"""The forecast run workflow: one run end to end, each step an activity that is safe to repeat
(04-forecasting-engine §12.1).

It runs on the `horizon-forecast` task queue, apart from ingestion, since a run holds a tenant's whole panel. Its
id names the run (`t-<tenant>:forecast-run:<run id>`), so a run starts once, and a retried activity reuses the
run id. Activities take the tenant from the verified grant (`current_tenant()`), never from the input.

Cancelling the workflow marks the run `cancelled`; an activity that fails for good marks it `failed`. Either way
the run never completes and the scope's published run stays as it was.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import date, timedelta
from uuid import UUID

from temporalio import activity, workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError, CancelledError

with workflow.unsafe.imports_passed_through():
    from horizon.core.auditing import audited, not_audited
    from horizon.core.platform.object_storage import ObjectStorage
    from horizon.core.tenancy import TenantContext, current_tenant
    from horizon.core.unit_of_work import UnitOfWork
    from horizon.core.workflows.conventions import ACTIVITY_TIMEOUT, RETRY_POLICY, TenantScoped
    from horizon.modules.audit.api import Actor
    from horizon.modules.forecasting.application import runs
    from horizon.modules.forecasting.domain.errors import ForecastingError
    from horizon.modules.forecasting.domain.runs import RunManifest, RunStatus
    from horizon.modules.ingestion.api import IngestionError

FORECAST_TASK_QUEUE = "horizon-forecast"
RUN_KIND = "forecast-run"  # the workflow's type and the `kind` of its id
# A run's time budget: the grant is issued for it. Compute, with its retries, ends an hour before it, so the run is
# still marked failed under a valid grant. A run that needs more is started again as a new run, or moves to the
# cluster runner (§12).
RUN_BUDGET = timedelta(hours=6)
COMPUTE_ATTEMPT = timedelta(hours=2)
COMPUTE_WINDOW = RUN_BUDGET - timedelta(hours=1)
# Compute reports that it is alive: a lost worker is noticed in minutes, not after an attempt's timeout, and a
# cancellation reaches the activity.
HEARTBEAT = timedelta(seconds=30)
HEARTBEAT_TIMEOUT = timedelta(minutes=2)
# One run holds a tenant's panel in memory: one computes at a time per process. The other activities (complete,
# publish, end) keep their slots, so marking a run never waits behind another run's compute.
COMPUTE_SLOTS = 1
# Publication waits for projections that may still be loading: retried for a while, with no attempt limit.
PUBLISH_RETRY = RetryPolicy(initial_interval=timedelta(seconds=5), maximum_interval=timedelta(minutes=1))
PUBLISH_WINDOW = timedelta(hours=1)


@dataclass(frozen=True, kw_only=True)
class RunInput(TenantScoped):
    run_id: str
    manifest: str  # RunManifest as JSON, see `manifest_json`


@dataclass(frozen=True, kw_only=True)
class VerifyInput(TenantScoped):
    run_id: str
    tables: list[str]


@dataclass(frozen=True, kw_only=True)
class CompleteInput(TenantScoped):
    run_id: str
    output_manifest_sha256: str


@dataclass(frozen=True, kw_only=True)
class EndInput(TenantScoped):
    run_id: str
    status: str


def manifest_json(manifest: RunManifest) -> str:
    return json.dumps(
        {
            "scope": manifest.scope,
            "snapshot_id": str(manifest.snapshot_id),
            "as_of": manifest.as_of.isoformat(),
            "horizon": manifest.horizon,
            "configuration": dict(manifest.configuration),
        },
        sort_keys=True,
    )


def parse_manifest(body: str) -> RunManifest:
    raw = json.loads(body)
    return RunManifest(
        raw["scope"],
        UUID(raw["snapshot_id"]),
        date.fromisoformat(raw["as_of"]),
        int(raw["horizon"]),
        raw["configuration"],
    )


def _actor() -> Actor:
    return Actor.system(activity.info().workflow_id or "unknown")


def _tenant() -> TenantContext:
    context = current_tenant()  # bound by the worker's interceptor from the verified grant
    if context is None:
        raise ApplicationError("no tenant context: activities run behind TenantGrantInterceptor", non_retryable=True)
    return context


def _final(error: ForecastingError | IngestionError) -> ApplicationError:
    """A domain error as a failure Temporal does not retry: asking again cannot change it."""
    retry = isinstance(error, runs.ProjectionsNotReady)
    return ApplicationError(str(error), type=error.code, non_retryable=not retry)


async def _heartbeat() -> None:
    """Heartbeat until cancelled. The work runs in threads, so the event loop is free to send these."""
    while True:
        activity.heartbeat()
        await asyncio.sleep(HEARTBEAT.total_seconds())


class ForecastActivities:
    """The activities, holding the worker's database and lake clients and its code version."""

    def __init__(self, unit_of_work: UnitOfWork, storage: ObjectStorage, code_version: str) -> None:
        self._unit_of_work = unit_of_work
        self._storage = storage
        self._code_version = code_version
        self._computing = asyncio.Semaphore(COMPUTE_SLOTS)

    @activity.defn(name="forecasting.register")
    @audited("forecast_run.registered")
    async def register(self, arg: RunInput) -> str:
        try:
            run = await runs.register_run(
                self._unit_of_work,
                _tenant(),
                UUID(arg.run_id),
                parse_manifest(arg.manifest),
                code_version=self._code_version,
                actor=_actor(),
            )
        except (ForecastingError, IngestionError) as error:
            raise _final(error) from None
        return run.status.value

    @activity.defn(name="forecasting.compute")
    @not_audited("writes only the run's own immutable tables in the lake; completion is audited")
    async def compute(self, arg: RunInput) -> list[str]:
        beating = asyncio.create_task(_heartbeat())
        try:
            async with self._computing:
                return await runs.compute_run(self._unit_of_work, self._storage, _tenant(), UUID(arg.run_id))
        except (ForecastingError, IngestionError) as error:
            raise _final(error) from None
        finally:
            beating.cancel()

    @activity.defn(name="forecasting.verify")
    @not_audited("reads the run's tables and writes their output manifest; completion is audited")
    async def verify(self, arg: VerifyInput) -> str:
        try:
            return await runs.verify_run(self._storage, _tenant(), UUID(arg.run_id), arg.tables)
        except ForecastingError as error:
            raise _final(error) from None

    @activity.defn(name="forecasting.complete")
    @audited("forecast_run.completed")
    async def complete(self, arg: CompleteInput) -> str:
        try:
            run = await runs.complete_run(
                self._unit_of_work, _tenant(), UUID(arg.run_id), arg.output_manifest_sha256, actor=_actor()
            )
        except ForecastingError as error:
            raise _final(error) from None
        return run.status.value

    @activity.defn(name="forecasting.publish")
    @audited("forecast_run.published")
    async def publish(self, arg: RunInput) -> bool:
        try:
            return await runs.publish_run(self._unit_of_work, _tenant(), UUID(arg.run_id), actor=_actor())
        except ForecastingError as error:
            raise _final(error) from None

    @activity.defn(name="forecasting.end")
    @audited("forecast_run.cancelled", "forecast_run.failed")
    async def end(self, arg: EndInput) -> str:
        try:
            status = await runs.end_run(
                self._unit_of_work, _tenant(), UUID(arg.run_id), RunStatus(arg.status), actor=_actor()
            )
        except ForecastingError as error:
            raise _final(error) from None
        return status.value


@workflow.defn(name=RUN_KIND)
class ForecastRunWorkflow:
    @workflow.run
    async def run(self, arg: RunInput) -> bool:
        """Whether the run is the scope's published run at the end."""
        try:
            await workflow.execute_activity_method(
                ForecastActivities.register, arg, start_to_close_timeout=ACTIVITY_TIMEOUT, retry_policy=RETRY_POLICY
            )
            tables = await workflow.execute_activity_method(
                ForecastActivities.compute,
                arg,
                start_to_close_timeout=COMPUTE_ATTEMPT,
                schedule_to_close_timeout=COMPUTE_WINDOW,
                heartbeat_timeout=HEARTBEAT_TIMEOUT,
                retry_policy=RETRY_POLICY,
            )
            checked = VerifyInput(grant=arg.grant, run_id=arg.run_id, tables=tables)
            digest = await workflow.execute_activity_method(
                ForecastActivities.verify, checked, start_to_close_timeout=ACTIVITY_TIMEOUT, retry_policy=RETRY_POLICY
            )
            done = CompleteInput(grant=arg.grant, run_id=arg.run_id, output_manifest_sha256=digest)
            await workflow.execute_activity_method(
                ForecastActivities.complete, done, start_to_close_timeout=ACTIVITY_TIMEOUT, retry_policy=RETRY_POLICY
            )
        except asyncio.CancelledError:  # cancelled between activities
            await self._end(arg, RunStatus.CANCELLED)
            raise
        except ActivityError as error:  # an activity cancelled with the workflow, or failed for good
            cancelled = isinstance(error.cause, CancelledError)
            await self._end(arg, RunStatus.CANCELLED if cancelled else RunStatus.FAILED)
            raise
        # Completed: cancelling from here on leaves a completed run that is not published.
        return await workflow.execute_activity_method(
            ForecastActivities.publish,
            arg,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
            schedule_to_close_timeout=PUBLISH_WINDOW,
            retry_policy=PUBLISH_RETRY,
        )

    async def _end(self, arg: RunInput, status: RunStatus) -> None:
        end = EndInput(grant=arg.grant, run_id=arg.run_id, status=status.value)
        await workflow.execute_activity_method(
            ForecastActivities.end, end, start_to_close_timeout=ACTIVITY_TIMEOUT, retry_policy=RETRY_POLICY
        )
