"""Resuming an upload's inspect workflow, or a batch's stage workflow, that ran out of retries (#189): asking
again starts the next attempt under its own workflow id, once, from the row's state. Run `make up` first."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import pytest
from temporalio import activity, workflow
from temporalio.client import Client
from temporalio.common import RetryPolicy
from temporalio.service import RPCError, RPCStatusCode
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker
from temporalio.worker.workflow_sandbox import SandboxedWorkflowRunner
from test_ingestion import (
    ACTOR,
    API,
    CSV,
    MB,
    SD2_MAPPING,
    WORKER,
    RecordingStarter,
    _Resources,
    grants,
    http_put,
    new_tenant,
    runtime,
    uploaded,
)

from horizon.core.settings import load_settings
from horizon.core.temporal import connect
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.conventions import workflow_id
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.runs import GrantRuns, StartedRuns
from horizon.modules.ingestion import api as ingestion
from horizon.modules.ingestion.infrastructure.tables import MAX_ATTEMPTS
from horizon.modules.ingestion.workflows.uploads import INSPECT_KIND, STAGE_KIND, BatchInput, UploadInput

pytestmark = pytest.mark.integration

SHORT = RetryPolicy(initial_interval=timedelta(milliseconds=100), maximum_attempts=2)
TIMEOUT = timedelta(seconds=30)
Run = ingestion.Run


# ---- the row and the attempts, with the recording starter -------------------------------------------------- #


async def requested(work: Any, storage: Any, context: TenantContext, body: bytes) -> uuid.UUID:  # noqa: ANN401
    """An upload whose file is sent, as a tenant would send it; nothing has inspected it yet."""
    ticket = await ingestion.request_upload(
        work, storage, context, filename="vendas.csv", content_type=CSV, size=len(body), max_bytes=50 * MB, actor=ACTOR
    )
    assert http_put(ticket.url, body, ticket.headers) == 200
    return ticket.upload_id


def test_an_ended_inspection_resumes_once(migrated: str, sd2: bytes, tenants: list[TenantContext]) -> None:
    starter = RecordingStarter(runs={1: Run.ENDED})

    async def scenario() -> tuple[int, int]:
        acme = await new_tenant(tenants, "acme")
        async with runtime(API) as (work, storage):
            upload_id = await requested(work, storage, acme, sd2)
            await ingestion.complete_upload(work, starter, acme, upload_id)
            starter.runs[2] = Run.RUNNING
            await ingestion.complete_upload(work, starter, acme, upload_id)  # the resumed attempt runs: no third
            return (await ingestion.get_upload(work, acme, upload_id)).run_attempt, len(starter.attempts)

    attempt, calls = asyncio.run(scenario())

    assert starter.attempts == [1, 2, 2] and (attempt, calls) == (2, 3)


@pytest.mark.parametrize("run", [Run.RUNNING, Run.COMPLETED])
def test_a_running_or_completed_inspection_is_not_resumed(
    migrated: str, sd2: bytes, tenants: list[TenantContext], run: ingestion.Run
) -> None:
    starter = RecordingStarter(runs={1: run})

    async def scenario() -> int:
        acme = await new_tenant(tenants, "acme")
        async with runtime(API) as (work, storage):
            upload_id = await requested(work, storage, acme, sd2)
            await ingestion.complete_upload(work, starter, acme, upload_id)
            return (await ingestion.get_upload(work, acme, upload_id)).run_attempt

    assert asyncio.run(scenario()) == 1
    assert starter.attempts == [1]


def test_concurrent_requests_resume_once(migrated: str, sd2: bytes, tenants: list[TenantContext]) -> None:
    starter = RecordingStarter(runs={1: Run.ENDED})

    async def scenario() -> int:
        acme = await new_tenant(tenants, "acme")
        async with runtime(API) as (work, storage):
            upload_id = await requested(work, storage, acme, sd2)
            await asyncio.gather(*(ingestion.complete_upload(work, starter, acme, upload_id) for _ in range(5)))
            return (await ingestion.get_upload(work, acme, upload_id)).run_attempt

    assert asyncio.run(scenario()) == 2  # one took attempt 2; the others start that same id, which runs once
    assert set(starter.attempts) == {1, 2}


def test_an_inspected_upload_is_never_inspected_again(migrated: str, sd2: bytes, tenants: list[TenantContext]) -> None:
    starter = RecordingStarter(runs={1: Run.ENDED})

    async def scenario() -> int:
        acme = await new_tenant(tenants, "acme")
        upload = await uploaded(acme, sd2)
        async with runtime(API) as (work, _):
            await ingestion.complete_upload(work, starter, acme, upload.id)
            return (await ingestion.get_upload(work, acme, upload.id)).run_attempt

    assert asyncio.run(scenario()) == 1
    assert starter.attempts == []


@pytest.mark.parametrize("status", ["committed", "failed", "quarantined"])
def test_a_finished_batch_is_never_staged_again(
    migrated: str, sd2: bytes, tenants: list[TenantContext], status: str
) -> None:
    starter = RecordingStarter()

    async def scenario() -> int:
        acme = await new_tenant(tenants, "acme")
        upload = await uploaded(acme, sd2)
        async with runtime(API) as (work, _):
            await ingestion.save_mapping(work, acme, upload.id, SD2_MAPPING, actor=ACTOR)
            batch = await ingestion.start_ingestion(
                work, starter, acme, upload.id, dataset="demand_history", actor=ACTOR
            )
        async with runtime(WORKER) as (work, _), work.transaction(acme) as conn:
            await conn.exec_driver_sql(
                "UPDATE ingestion.batches SET status = $1, finished_at = now(), raw_prefix = 'raw/x', rows = 0,"
                ' problems = \'[{"code": "x"}]\' WHERE id = $2',
                (status, batch.id),
            )
        starter.runs[1] = Run.ENDED
        async with runtime(API) as (work, _):
            again = await ingestion.start_ingestion(
                work, starter, acme, upload.id, dataset="demand_history", actor=ACTOR
            )
        return again.run_attempt

    assert asyncio.run(scenario()) == 1
    assert starter.attempts == [1]  # the first start only


# ---- on the Temporal dev server ---------------------------------------------------------------------------- #

failing: set[str] = set()  # activity names that fail while listed, as if the store or the database were down


def flaky(activities: list[Callable[..., Any]]) -> list[Callable[..., Any]]:
    """The worker's activities, each failing while its name is in `failing`."""
    wrapped = []
    for fn in activities:
        definition = activity._Definition.from_callable(fn)  # noqa: SLF001 - the activity's registered name
        assert definition is not None and definition.name is not None
        name = definition.name
        arg_type = UploadInput if name == "ingestion.inspect" else BatchInput

        def make(fn: Callable[..., Any] = fn, name: str = name, arg_type: type = arg_type) -> Callable[..., Any]:
            async def run(arg: Any) -> Any:  # noqa: ANN401
                if name in failing:
                    raise RuntimeError("the store is down")
                return await fn(arg)

            run.__annotations__ = {"arg": arg_type, "return": Any}
            return activity.defn(name=name)(run)

        wrapped.append(make())
    return wrapped


# The workflows under their real types, with a short retry policy: an attempt runs out of retries in seconds.
@workflow.defn(name=INSPECT_KIND)
class ShortInspect:
    @workflow.run
    async def run(self, arg: UploadInput) -> str:
        return str(
            await workflow.execute_activity(
                "ingestion.inspect", arg, start_to_close_timeout=TIMEOUT, retry_policy=SHORT
            )
        )


@workflow.defn(name=STAGE_KIND)
class ShortStage:
    @workflow.run
    async def run(self, arg: BatchInput) -> str:
        status = ""
        for step in ("ingestion.stage", "ingestion.validate", "ingestion.commit"):
            status = str(await workflow.execute_activity(step, arg, start_to_close_timeout=TIMEOUT, retry_policy=SHORT))
            if status not in ("staged", "validated"):
                break
        return status


def with_workers(scenario: Callable[[Client, str, Callable[[bool], Any]], Awaitable[Any]]) -> Any:  # noqa: ANN401
    """`scenario(client, queue, worker)`: `worker(short)` runs a worker of the short workflows or of the real ones."""
    queue = f"test-resume-{uuid.uuid4().hex[:8]}"

    async def run() -> Any:  # noqa: ANN401
        client = await connect(load_settings())
        async with runtime(WORKER) as (work, storage):
            activities = flaky(list(ingestion.worker_activities(_Resources(work, storage))))

            def worker(short: bool) -> Worker:
                workflows = [ShortInspect, ShortStage] if short else list(ingestion.WORKFLOWS)
                return Worker(
                    client,
                    task_queue=queue,
                    workflows=workflows,
                    activities=activities,
                    interceptors=[TenantGrantInterceptor(grants(), GrantRuns.in_postgres(work))],
                    # The short workflows are this module's, which the sandbox does not import.
                    workflow_runner=UnsandboxedWorkflowRunner() if short else SandboxedWorkflowRunner(),
                )

            return await scenario(client, queue, worker)

    failing.clear()
    try:
        return asyncio.run(run())
    finally:
        failing.clear()


async def _result(client: Client, context: TenantContext, kind: str, key: str) -> str:
    return str(await client.get_workflow_handle(workflow_id(str(context.tenant_id), kind, key)).result())


async def _exists(client: Client, context: TenantContext, kind: str, key: str) -> bool:
    try:
        await client.get_workflow_handle(workflow_id(str(context.tenant_id), kind, key)).describe()
    except RPCError as exc:
        if exc.status is RPCStatusCode.NOT_FOUND:
            return False
        raise
    return True


def test_an_inspection_that_ran_out_of_retries_resumes(migrated: str, sd2: bytes, tenants: list[TenantContext]) -> None:
    async def scenario(client: Client, queue: str, worker: Callable[[bool], Worker]) -> tuple[Any, ...]:
        acme = await new_tenant(tenants, "acme")
        async with runtime(API) as (work, storage):
            starter = ingestion.TemporalStarter(client, grants(), StartedRuns.in_postgres(work), task_queue=queue)
            upload_id = await requested(work, storage, acme, sd2)
            failing.add("ingestion.inspect")
            async with worker(True):
                await ingestion.complete_upload(work, starter, acme, upload_id)
                with pytest.raises(Exception, match="failed"):
                    await _result(client, acme, INSPECT_KIND, str(upload_id))
                waiting = await ingestion.get_upload(work, acme, upload_id)
            failing.clear()
            async with worker(False):
                await asyncio.gather(*(ingestion.complete_upload(work, starter, acme, upload_id) for _ in range(3)))
                result = await _result(client, acme, INSPECT_KIND, f"{upload_id}.r2")
                third = await _exists(client, acme, INSPECT_KIND, f"{upload_id}.r3")
            done = await ingestion.get_upload(work, acme, upload_id)
        return waiting, result, third, done

    waiting, result, third, done = with_workers(scenario)

    assert waiting.status is ingestion.UploadStatus.AWAITING_FILE and waiting.run_attempt == 1
    assert result == "inspected" and not third  # three concurrent requests resumed it once
    assert done.status is ingestion.UploadStatus.INSPECTED and done.run_attempt == 2


def test_a_stage_that_ran_out_of_retries_resumes_from_the_batch_state(
    migrated: str, sd2: bytes, tenants: list[TenantContext]
) -> None:
    async def scenario(client: Client, queue: str, worker: Callable[[bool], Worker]) -> tuple[Any, ...]:
        acme = await new_tenant(tenants, "acme")
        upload = await uploaded(acme, sd2)
        async with runtime(API) as (work, _):
            starter = ingestion.TemporalStarter(client, grants(), StartedRuns.in_postgres(work), task_queue=queue)
            await ingestion.save_mapping(work, acme, upload.id, SD2_MAPPING, actor=ACTOR)
            failing.add("ingestion.commit")  # staged and validated, then the commit fails until retries run out
            async with worker(True):
                batch = await ingestion.start_ingestion(
                    work, starter, acme, upload.id, dataset="demand_history", actor=ACTOR
                )
                with pytest.raises(Exception, match="failed"):
                    await _result(client, acme, STAGE_KIND, str(upload.id))
                waiting = await ingestion.get_batch(work, acme, batch.id)
            failing.clear()
            async with worker(False):  # the real workflow resumes it
                await ingestion.start_ingestion(work, starter, acme, upload.id, dataset="demand_history", actor=ACTOR)
                result = await _result(client, acme, STAGE_KIND, f"{upload.id}.r2")
                resumed = client.get_workflow_handle(workflow_id(str(acme.tenant_id), STAGE_KIND, f"{upload.id}.r2"))
                await Replayer(
                    workflows=list(ingestion.WORKFLOWS), data_converter=client.data_converter
                ).replay_workflow(await resumed.fetch_history())
            done = await ingestion.get_batch(work, acme, batch.id)
            again = await ingestion.start_ingestion(
                work, starter, acme, upload.id, dataset="demand_history", actor=ACTOR
            )
        return waiting, result, done, again

    waiting, result, done, again = with_workers(scenario)

    assert waiting.status is ingestion.BatchStatus.VALIDATED and waiting.run_attempt == 1
    assert result == "committed"
    assert done.status is ingestion.BatchStatus.COMMITTED and done.run_attempt == 2
    assert again.run_attempt == 2  # a committed batch is never staged again


def test_resuming_stops_at_the_last_attempt(migrated: str, sd2: bytes, tenants: list[TenantContext]) -> None:
    starter = RecordingStarter(runs={n: Run.ENDED for n in range(1, 102)})

    async def scenario() -> int:
        acme = await new_tenant(tenants, "acme")
        async with runtime(API) as (work, storage):
            upload_id = await requested(work, storage, acme, sd2)
            async with work.transaction(acme) as conn:
                await conn.exec_driver_sql(
                    "UPDATE ingestion.uploads SET run_attempt = $1 WHERE id = $2", (MAX_ATTEMPTS - 1, upload_id)
                )
            for _ in range(3):
                await ingestion.complete_upload(work, starter, acme, upload_id)
            return (await ingestion.get_upload(work, acme, upload_id)).run_attempt

    assert asyncio.run(scenario()) == MAX_ATTEMPTS  # no error, and no attempt past the last
    assert max(starter.attempts) == MAX_ATTEMPTS
