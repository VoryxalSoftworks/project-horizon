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
from collections.abc import Awaitable, Callable, Sequence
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
    from horizon.modules.forecasting.application import export_files, runs
    from horizon.modules.forecasting.domain.errors import ForecastingError
    from horizon.modules.forecasting.domain.runs import RunManifest, RunStatus
    from horizon.modules.ingestion.api import IngestionError

FORECAST_TASK_QUEUE = "horizon-forecast"
# Compute alone: one run holds a tenant's panel in memory, so its workers take one at a time
# (`max_concurrent_activities=1`). A run waits for one in Temporal, where no attempt's timeout runs, and the
# small steps on FORECAST_TASK_QUEUE never wait behind a compute.
FORECAST_COMPUTE_QUEUE = "horizon-forecast-compute"
RUN_KIND = "forecast-run"  # the workflow's type and the `kind` of its id
# Every step has a window, retries included, and the grant covers their sum, so a run that fails is still marked
# failed under a valid grant. A run that needs more compute is started again as a new run, or moves to the cluster
# runner (§12).
STEP_WINDOW = timedelta(minutes=10)  # register, verify, complete, end
COMPUTE_ATTEMPT = timedelta(hours=2)
COMPUTE_WINDOW = timedelta(hours=5)  # waiting for a compute worker included
PUBLISH_WINDOW = timedelta(minutes=30)  # publication waits for projections that may still be loading
# The projection load (issue #18), on its own queue: workflows/projection.py.
PROJECTION_TASK_QUEUE = "horizon-projection-load"
PROJECT = "forecasting.project"
LOAD_ATTEMPT = timedelta(minutes=30)
LOAD_WINDOW = timedelta(hours=1)  # waiting for a load worker and for the tenant's earlier load included
LOAD_HEARTBEAT_TIMEOUT = timedelta(minutes=2)
_PROJECTIONS = "projections-18"  # the patch that added the load: runs started before it publish without
# 7 h 40 min: the grant's TTL.
RUN_BUDGET = COMPUTE_WINDOW + LOAD_WINDOW + PUBLISH_WINDOW + 5 * STEP_WINDOW + timedelta(minutes=20)
# Compute reports that it is alive: a lost worker is noticed in minutes, not after an attempt's timeout, and a
# cancellation reaches the activity.
HEARTBEAT = timedelta(seconds=30)
HEARTBEAT_TIMEOUT = timedelta(minutes=2)
PUBLISH_RETRY = RetryPolicy(initial_interval=timedelta(seconds=5), maximum_interval=timedelta(minutes=1))


@dataclass(frozen=True, kw_only=True)
class RunInput(TenantScoped):
    run_id: str
    manifest: str  # RunManifest as JSON, see `manifest_json`
    compute_queue: str = FORECAST_COMPUTE_QUEUE


@dataclass(frozen=True, kw_only=True)
class VerifyInput(TenantScoped):
    run_id: str
    tables: list[str]


@dataclass(frozen=True, kw_only=True)
class CompleteInput(TenantScoped):
    run_id: str
    output_manifest_sha256: str


@dataclass(frozen=True, kw_only=True)
class ProjectInput(TenantScoped):
    run_id: str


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

    def __init__(
        self,
        unit_of_work: UnitOfWork,
        storage: ObjectStorage,
        code_version: str,
        projections: Sequence[runs.Projection] = (),
    ) -> None:
        self._unit_of_work = unit_of_work
        self._storage = storage
        self._code_version = code_version
        self._projections = tuple(projections)  # what publication waits for: none without ClickHouse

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
            accuracy = await export_files.holdout_accuracy(
                self._unit_of_work, self._storage, _tenant(), UUID(arg.run_id)
            )
            run = await runs.complete_run(
                self._unit_of_work,
                _tenant(),
                UUID(arg.run_id),
                arg.output_manifest_sha256,
                actor=_actor(),
                accuracy=accuracy,
            )
        except ForecastingError as error:
            raise _final(error) from None
        return run.status.value

    @activity.defn(name="forecasting.projections")
    @not_audited("reads this worker's configuration")
    async def projections(self, arg: RunInput) -> bool:
        """Whether runs are projected here, so the workflow loads the run before it publishes."""
        del arg
        return bool(self._projections)

    @activity.defn(name="forecasting.publish")
    @audited("forecast_run.published")
    async def publish(self, arg: RunInput) -> bool:
        try:
            return await runs.publish_run(
                self._unit_of_work, _tenant(), UUID(arg.run_id), projections=self._projections, actor=_actor()
            )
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
            await self._step(ForecastActivities.register, arg)
            tables = await workflow.execute_activity_method(
                ForecastActivities.compute,
                arg,
                task_queue=arg.compute_queue,
                start_to_close_timeout=COMPUTE_ATTEMPT,
                schedule_to_close_timeout=COMPUTE_WINDOW,
                heartbeat_timeout=HEARTBEAT_TIMEOUT,
                retry_policy=RETRY_POLICY,
            )
            digest = await self._step(
                ForecastActivities.verify, VerifyInput(grant=arg.grant, run_id=arg.run_id, tables=tables)
            )
            done = CompleteInput(grant=arg.grant, run_id=arg.run_id, output_manifest_sha256=digest)
            await self._step(ForecastActivities.complete, done)
        except asyncio.CancelledError:  # cancelled between activities
            await self._end(arg, RunStatus.CANCELLED)
            raise
        except ActivityError as error:  # an activity cancelled with the workflow, or failed for good
            cancelled = isinstance(error.cause, CancelledError)
            await self._end(arg, RunStatus.CANCELLED if cancelled else RunStatus.FAILED)
            raise
        # Completed: cancelling from here on, or a failed load, leaves a completed run that is not published.
        if workflow.patched(_PROJECTIONS) and await self._step(ForecastActivities.projections, arg):
            await workflow.execute_activity(
                PROJECT,
                ProjectInput(grant=arg.grant, run_id=arg.run_id),
                result_type=int,
                task_queue=PROJECTION_TASK_QUEUE,
                start_to_close_timeout=LOAD_ATTEMPT,
                schedule_to_close_timeout=LOAD_WINDOW,
                heartbeat_timeout=LOAD_HEARTBEAT_TIMEOUT,
                retry_policy=RETRY_POLICY,
            )
        return await workflow.execute_activity_method(
            ForecastActivities.publish,
            arg,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
            schedule_to_close_timeout=PUBLISH_WINDOW,
            retry_policy=PUBLISH_RETRY,
        )

    async def _step[Arg, Result](
        self, step: Callable[[ForecastActivities, Arg], Awaitable[Result]], arg: Arg
    ) -> Result:
        return await workflow.execute_activity_method(
            step,
            arg,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
            schedule_to_close_timeout=STEP_WINDOW,
            retry_policy=RETRY_POLICY,
        )

    async def _end(self, arg: RunInput, status: RunStatus) -> None:
        """Mark the run. If that fails too (the run was never registered, say), the step's own error is what the
        workflow fails with: the caller re-raises it."""
        try:
            await self._step(ForecastActivities.end, EndInput(grant=arg.grant, run_id=arg.run_id, status=status.value))
        except ActivityError:
            workflow.logger.warning("the run could not be marked", extra={"status": status.value})
