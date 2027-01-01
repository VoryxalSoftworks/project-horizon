"""The forecast run workflow: one run end to end, each step an activity that is safe to repeat
(04-forecasting-engine §12.1).

It runs on the `horizon-forecast` task queue, apart from ingestion, since a run holds a tenant's whole panel. Its
id names the run (`t-<tenant>:forecast-run:<run id>`), so a run starts once, and a retried activity reuses the
run id. Activities take the tenant from the verified grant (`current_tenant()`), never from the input.

Cancelling the workflow marks the run `cancelled`; an activity that fails for good marks it `failed`. Either way
the run never completes and the scope's published run stays as it was. The run's row decides between a cancellation and
the completion: when the run completed first, cancelling changes nothing and the run is published.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

from temporalio import activity, workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError, CancelledError
from temporalio.exceptions import TimeoutError as TemporalTimeout

with workflow.unsafe.imports_passed_through():
    from horizon.core.auditing import audited, not_audited
    from horizon.core.platform.object_storage import ObjectStorage
    from horizon.core.tenancy import TenantContext, current_tenant
    from horizon.core.unit_of_work import UnitOfWork
    from horizon.core.workflows.conventions import ACTIVITY_TIMEOUT, RETRY_POLICY, TenantScoped
    from horizon.core.workflows.projection_queue import (
        LOAD_ATTEMPT,
        LOAD_HEARTBEAT_TIMEOUT,
        LOAD_RETRY,
        LOAD_WINDOW,
        PROJECTION_TASK_QUEUE,
    )
    from horizon.modules.audit.api import Actor
    from horizon.modules.forecasting.application import export_files, runs
    from horizon.modules.forecasting.domain.errors import ForecastingError
    from horizon.modules.forecasting.domain.runs import RunFailure, RunStatus
    from horizon.modules.forecasting.workflows.run_input import (
        COMPUTE_ATTEMPT,
        COMPUTE_WINDOW,
        END_WINDOW,
        PROJECT,
        PUBLISH_WINDOW,
        RUN_KIND,
        SEGMENT,
        SEGMENT_ATTEMPT,
        SEGMENT_ATTEMPTS,
        SEGMENT_WINDOW,
        STEP_WINDOW,
        ProjectInput,
        RunInput,
        parse_manifest,
        parse_request,
    )
    from horizon.modules.ingestion.api import IngestionError

_PROJECTIONS = "projections-18"  # the patch that added the load: runs started before it publish without
# Compute reports that it is alive: a lost worker is noticed in minutes, not after an attempt's timeout, and a
# cancellation reaches the activity.
HEARTBEAT = timedelta(seconds=30)
HEARTBEAT_TIMEOUT = timedelta(minutes=2)
SEGMENT_RETRY = RetryPolicy(maximum_interval=timedelta(minutes=1), maximum_attempts=SEGMENT_ATTEMPTS)
# The failures that are errors of the module; the others are what the workflow or the reader makes of a run.
_FAILURES = frozenset(RunFailure)
_OWN_ERRORS = _FAILURES - {RunFailure.TIMED_OUT, RunFailure.LOST, RunFailure.FAILED}
END_RETRY = RetryPolicy(maximum_interval=timedelta(minutes=1))  # as often as `END_WINDOW` holds
PUBLISH_RETRY = RetryPolicy(initial_interval=timedelta(seconds=5), maximum_interval=timedelta(minutes=1))


@dataclass(frozen=True, kw_only=True)
class VerifyInput(TenantScoped):
    run_id: str
    tables: list[str]


@dataclass(frozen=True, kw_only=True)
class CompleteInput(TenantScoped):
    run_id: str
    output_manifest_sha256: str


@dataclass(frozen=True, kw_only=True)
class SegmentInput(TenantScoped):
    run_id: str


@dataclass(frozen=True, kw_only=True)
class EndInput(TenantScoped):
    run_id: str
    status: str
    failure: str | None = None  # a `RunFailure`; none for a cancelled run, and from a worker of before #434


def failure_of(error: ActivityError) -> RunFailure:
    """Why a run fails: the module's own error that a step raised, a step out of time (a worker that keeps dying is
    one), or `FAILED`. Nothing else of the error leaves the workflow: its message can hold a value or a path."""
    cause = error.cause
    if isinstance(cause, TemporalTimeout):
        return RunFailure.TIMED_OUT
    if isinstance(cause, ApplicationError) and cause.non_retryable and cause.type in _OWN_ERRORS:
        return RunFailure(cause.type)
    return RunFailure.FAILED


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
        model_cache: Path | None = None,
        pretrained: bool = False,
    ) -> None:
        self._pretrained = pretrained  # whether a run asked for through the API has the pretrained models
        self._model_cache = model_cache  # where pretrained models' weights are kept; None: the default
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
                parse_manifest(arg.manifest)
                if arg.manifest
                else runs.manifest_of(parse_request(arg.request), pretrained=self._pretrained),
                code_version=self._code_version,
                requested_by=arg.requested_by or None,
                actor=_actor(),
            )
            await runs.refuse_too_many_series(self._unit_of_work, _tenant(), UUID(arg.run_id), arg.max_series)
        except (ForecastingError, IngestionError) as error:
            raise _final(error) from None
        return run.status.value

    @activity.defn(name="forecasting.compute")
    @not_audited("writes only the run's own immutable tables in the lake; completion is audited")
    async def compute(self, arg: RunInput) -> list[str]:
        beating = asyncio.create_task(_heartbeat())
        try:
            # A snapshot that nobody counted is counted here, where reading a whole one has the time and the heartbeats.
            await runs.refuse_too_many_series(
                self._unit_of_work, _tenant(), UUID(arg.run_id), arg.max_series, storage=self._storage
            )
            return await runs.compute_run(
                self._unit_of_work, self._storage, _tenant(), UUID(arg.run_id), model_cache=self._model_cache
            )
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
        failure = None
        if arg.failure is not None:  # a code of a later version is not known here: the run still ends
            failure = RunFailure(arg.failure) if arg.failure in _FAILURES else RunFailure.FAILED
        try:
            status = await runs.end_run(
                self._unit_of_work, _tenant(), UUID(arg.run_id), RunStatus(arg.status), actor=_actor(), failure=failure
            )
        except ForecastingError as error:
            raise _final(error) from None
        return status.value


async def _to_the_end[Result](work: Coroutine[Any, Any, Result]) -> Result:
    """Do `work` to its end though the workflow is cancelled meanwhile. Temporal cancels a workflow once."""
    doing = asyncio.ensure_future(work)
    try:
        return await asyncio.shield(doing)
    except asyncio.CancelledError:
        return await doing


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
            if arg.segments:
                tables += await workflow.execute_activity(
                    SEGMENT,
                    SegmentInput(grant=arg.grant, run_id=arg.run_id),
                    result_type=list[str],
                    task_queue=arg.compute_queue,
                    start_to_close_timeout=SEGMENT_ATTEMPT,
                    schedule_to_close_timeout=SEGMENT_WINDOW,
                    heartbeat_timeout=HEARTBEAT_TIMEOUT,
                    retry_policy=SEGMENT_RETRY,
                )
            digest = await self._step(
                ForecastActivities.verify, VerifyInput(grant=arg.grant, run_id=arg.run_id, tables=tables)
            )
            done = CompleteInput(grant=arg.grant, run_id=arg.run_id, output_manifest_sha256=digest)
            await self._step(ForecastActivities.complete, done)
        except asyncio.CancelledError:  # cancelled between activities
            if await self._end(arg, RunStatus.CANCELLED) is not RunStatus.COMPLETED:
                raise
        except ActivityError as error:  # an activity cancelled with the workflow, or failed for good
            if not isinstance(error.cause, CancelledError):
                await self._end(arg, RunStatus.FAILED, failure_of(error))
                raise
            if await self._end(arg, RunStatus.CANCELLED) is not RunStatus.COMPLETED:
                raise
        # Completed: cancelling changes nothing from here on, and a failed load leaves a run that is not published.
        return await _to_the_end(self._publish(arg))

    async def _publish(self, arg: RunInput) -> bool:
        if workflow.patched(_PROJECTIONS) and await self._step(ForecastActivities.projections, arg):
            await workflow.execute_activity(
                PROJECT,
                ProjectInput(grant=arg.grant, run_id=arg.run_id),
                result_type=int,
                task_queue=PROJECTION_TASK_QUEUE,
                start_to_close_timeout=LOAD_ATTEMPT,
                schedule_to_close_timeout=LOAD_WINDOW,
                heartbeat_timeout=LOAD_HEARTBEAT_TIMEOUT,
                retry_policy=LOAD_RETRY,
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

    async def _end(self, arg: RunInput, status: RunStatus, failure: RunFailure | None = None) -> RunStatus | None:
        """Mark the run, and say how it ended: `completed` when it completed first. If that fails too (the run was never
        registered, say), None, and the step's own error is what the workflow fails with: the caller re-raises it."""
        try:
            ended = EndInput(grant=arg.grant, run_id=arg.run_id, status=status.value, failure=failure)
            return RunStatus(
                await _to_the_end(
                    workflow.execute_activity_method(
                        ForecastActivities.end,
                        ended,
                        start_to_close_timeout=ACTIVITY_TIMEOUT,
                        schedule_to_close_timeout=END_WINDOW,
                        retry_policy=END_RETRY,
                    )
                )
            )
        except ActivityError:
            workflow.logger.warning("the run could not be marked", extra={"status": status.value})
            return None
