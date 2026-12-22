"""A tenant grant drives one workflow run chain, on the Temporal dev server with the record in PostgreSQL
(horizon.core.workflows.runs, 08 §4.1). Run `make up` first."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from temporalio import activity, workflow
from temporalio.api.common.v1 import WorkflowExecution
from temporalio.api.enums.v1 import EventType
from temporalio.api.workflowservice.v1 import ResetWorkflowExecutionRequest
from temporalio.client import Client, WorkflowFailureError
from temporalio.common import RetryPolicy, WorkflowIDConflictPolicy, WorkflowIDReusePolicy
from temporalio.converter import WorkflowSerializationContext
from temporalio.exceptions import ActivityError, ApplicationError
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from horizon.core.database import create_database_engine
from horizon.core.db_roles import API, INGEST, WORKER
from horizon.core.grants import TenantGrants, tenant_grants_from_settings
from horizon.core.settings import load_settings
from horizon.core.temporal import connect
from horizon.core.tenancy import TenantContext, current_tenant
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.conventions import TenantScoped, start_tenant_workflow
from horizon.core.workflows.interceptor import REJECTED, TenantGrantInterceptor
from horizon.core.workflows.runs import GrantRuns, StartedRuns

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("migrated")]

KIND = "grant-chain"


@dataclass(frozen=True, kw_only=True)
class ChainInput(TenantScoped):
    label: str
    continues: int = 0  # how many times the workflow continues as new
    fail_first: bool = False  # the first attempt of each activity fails, and the retry succeeds
    wait_first: bool = False  # wait for the `release` signal before the first activity
    hold: bool = False  # wait for the `release` signal after the first activity
    local: bool = False  # run the step as a local activity


ran: list[tuple[str, str]] = []  # (label, tenant) of each activity that ran past the interceptor


@activity.defn(name="grant-chain.step")
async def step(arg: ChainInput) -> None:
    if arg.fail_first and activity.info().attempt == 1:
        raise RuntimeError("a transient failure")
    context = current_tenant()
    assert context is not None
    ran.append((arg.label, str(context.tenant_id)))


@workflow.defn(name=KIND)
class ChainWorkflow:
    def __init__(self) -> None:
        self._released = False

    @workflow.signal
    def release(self) -> None:
        self._released = True

    @workflow.run
    async def run(self, arg: ChainInput) -> str:
        retry = RetryPolicy(initial_interval=timedelta(milliseconds=100), maximum_attempts=3)
        if arg.wait_first:
            await workflow.wait_condition(lambda: self._released)
        if arg.local:
            await workflow.execute_local_activity(
                step, arg, start_to_close_timeout=timedelta(seconds=30), retry_policy=retry
            )
        else:
            await workflow.execute_activity(step, arg, start_to_close_timeout=timedelta(seconds=30), retry_policy=retry)
        if arg.hold:
            await workflow.wait_condition(lambda: self._released)
        if arg.continues:
            workflow.continue_as_new(replace(arg, continues=arg.continues - 1, hold=False))
        return workflow.info().first_execution_run_id


def grants() -> TenantGrants:
    found = tenant_grants_from_settings(load_settings())
    assert found is not None
    return found


@asynccontextmanager
async def database(role: str, **settings: Any) -> AsyncIterator[UnitOfWork]:  # noqa: ANN401
    engine = create_database_engine(load_settings(local_database_role=role).model_copy(update=settings))
    try:
        yield UnitOfWork(engine)
    finally:
        await engine.dispose()


@dataclass(frozen=True)
class Stack:
    client: Client
    queue: str
    work: UnitOfWork  # the worker's
    starter: UnitOfWork  # the API's

    async def start(self, context: TenantContext, *, starter: UnitOfWork | None = None, **fields: Any) -> Any:  # noqa: ANN401 - a workflow handle
        return await start_tenant_workflow(
            self.client,
            grants(),
            StartedRuns.in_postgres(starter or self.starter),
            context,
            ChainWorkflow.run,
            lambda grant: ChainInput(grant=grant, **fields),
            kind=KIND,
            key=uuid.uuid4().hex,
            task_queue=self.queue,
        )

    async def recorded(self, context: TenantContext) -> list[str]:
        async with self.work.transaction(context) as connection:
            rows = await connection.execute(text("SELECT first_run_id FROM platform.grant_runs"))
            return [str(row) for row in rows.scalars()]


def with_stack(scenario: Callable[[Stack], Awaitable[Any]]) -> Any:  # noqa: ANN401
    queue = f"test-grant-runs-{uuid.uuid4().hex[:8]}"
    ran.clear()

    async def run() -> Any:  # noqa: ANN401
        client = await connect(load_settings())
        async with (
            database(WORKER) as work,
            database(API) as starter,
            Worker(
                client,
                task_queue=queue,
                workflows=[ChainWorkflow],
                activities=[step],
                interceptors=[TenantGrantInterceptor(grants(), GrantRuns.in_postgres(work))],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ),
        ):
            return await scenario(Stack(client, queue, work, starter))

    return asyncio.run(run())


def rejection(failure: WorkflowFailureError) -> ApplicationError:
    assert isinstance(failure.cause, ActivityError)
    cause = failure.cause.cause
    assert isinstance(cause, ApplicationError)
    return cause


def test_a_grant_drives_its_chain_through_continue_as_new_and_retries() -> None:
    context = TenantContext(uuid.uuid4())

    async def scenario(stack: Stack) -> tuple[str, str, list[str]]:
        handle = await stack.start(context, label="honest", continues=2, fail_first=True)
        chain = await handle.result()
        return chain, handle.first_execution_run_id, await stack.recorded(context)

    chain, first_run, recorded = with_stack(scenario)

    assert ran == [("honest", str(context.tenant_id))] * 3  # three runs, each after one retried attempt
    assert chain == first_run
    assert recorded == [first_run]


@pytest.mark.parametrize("policy", ["allow-duplicate", "terminate-existing"])
def test_a_copied_grant_fails_closed_on_a_new_start(policy: str) -> None:
    context = TenantContext(uuid.uuid4())

    async def scenario(stack: Stack) -> ApplicationError:
        honest = await stack.start(context, label="honest", hold=policy == "terminate-existing")
        if policy == "allow-duplicate":
            await honest.result()  # closed: the id may be started again
        else:
            async with asyncio.timeout(30):
                while not ran:  # running, past its first activity
                    await asyncio.sleep(0.05)
        copied = await _input_of(stack.client, honest.id)
        with pytest.raises(WorkflowFailureError) as failed:
            # An attacker's start: the same id, a copy of the grant, other input.
            await stack.client.execute_workflow(
                ChainWorkflow.run,
                replace(copied, label="attacker"),
                id=honest.id,
                task_queue=stack.queue,
                id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
                id_conflict_policy=WorkflowIDConflictPolicy.TERMINATE_EXISTING,
            )
        assert await stack.recorded(context) == [honest.first_execution_run_id]
        return rejection(failed.value)

    cause = with_stack(scenario)

    assert cause.type == REJECTED and cause.non_retryable
    assert "another run" in str(cause)
    assert [label for label, _ in ran] == ["honest"]  # nothing ran for the attacker


def test_a_reset_run_keeps_its_chain() -> None:
    context = TenantContext(uuid.uuid4())

    async def scenario(stack: Stack) -> tuple[str, str]:
        handle = await stack.start(context, label="honest")
        await handle.result()
        events = [event async for event in handle.fetch_history_events()]
        first_task = next(e for e in events if e.event_type == EventType.EVENT_TYPE_WORKFLOW_TASK_COMPLETED)
        reset = await stack.client.workflow_service.reset_workflow_execution(
            ResetWorkflowExecutionRequest(
                namespace=stack.client.namespace,
                workflow_execution=WorkflowExecution(workflow_id=handle.id, run_id=handle.result_run_id),
                reason="test",
                workflow_task_finish_event_id=first_task.event_id,
                request_id=str(uuid.uuid4()),
            )
        )
        chain = await stack.client.get_workflow_handle(handle.id, run_id=reset.run_id).result()
        return chain, handle.first_execution_run_id

    chain, first_run = with_stack(scenario)

    assert chain == first_run
    assert [label for label, _ in ran] == ["honest", "honest"]  # the reset run ran its activity again


def test_a_local_activity_carries_the_chain() -> None:
    context = TenantContext(uuid.uuid4())

    async def scenario(stack: Stack) -> tuple[str, list[str]]:
        handle = await stack.start(context, label="honest", local=True, continues=1)
        await handle.result()
        return handle.first_execution_run_id, await stack.recorded(context)

    first_run, recorded = with_stack(scenario)

    assert recorded == [first_run]
    assert [label for label, _ in ran] == ["honest", "honest"]


def test_the_record_is_isolated_per_tenant() -> None:
    acme, other = TenantContext(uuid.uuid4()), TenantContext(uuid.uuid4())

    async def scenario(stack: Stack) -> list[str]:
        await (await stack.start(acme, label="honest")).result()
        with pytest.raises(DBAPIError, match="row-level security"):
            async with stack.work.transaction(other) as connection:
                await connection.execute(
                    text(
                        "INSERT INTO platform.grant_runs (tenant_id, grant_digest, first_run_id, expires_at)"
                        " VALUES (:tenant, :digest, 'forged', now())"
                    ),
                    {"tenant": acme.tenant_id, "digest": bytes(32)},
                )
        return await stack.recorded(other)

    assert with_stack(scenario) == []


def test_a_start_records_its_chain_before_any_activity() -> None:
    context = TenantContext(uuid.uuid4())

    async def scenario(stack: Stack) -> tuple[str, list[str], bool]:
        handle = await stack.start(context, label="honest", wait_first=True)
        recorded = await stack.recorded(context)
        issued = (await _input_of(stack.client, handle.id)).grant
        async with stack.work.transaction(context) as connection:
            expires_at = (await connection.execute(text("SELECT expires_at FROM platform.grant_runs"))).scalar_one()
        assert ran == []
        await handle.signal(ChainWorkflow.release)
        await handle.result()  # the first activity finds its own chain
        assert await stack.recorded(context) == recorded
        return handle.first_execution_run_id, recorded, expires_at.timestamp() == issued.expires_at

    first_run, recorded, same_expiry = with_stack(scenario)

    assert recorded == [first_run] and same_expiry
    assert [label for label, _ in ran] == ["honest"]


def test_a_copy_started_before_the_first_activity_fails_closed() -> None:
    context = TenantContext(uuid.uuid4())

    async def scenario(stack: Stack) -> ApplicationError:
        honest = await stack.start(context, label="honest", wait_first=True)
        copied = await _input_of(stack.client, honest.id)
        with pytest.raises(WorkflowFailureError) as failed:
            await stack.client.execute_workflow(
                ChainWorkflow.run,
                replace(copied, label="attacker", wait_first=False),
                id=honest.id,
                task_queue=stack.queue,
                id_conflict_policy=WorkflowIDConflictPolicy.TERMINATE_EXISTING,
            )
        assert await stack.recorded(context) == [honest.first_execution_run_id]
        return rejection(failed.value)

    cause = with_stack(scenario)

    assert cause.type == REJECTED and cause.non_retryable
    assert "another run" in str(cause)
    assert ran == []  # neither the honest run, terminated before its first activity, nor the copy


def test_a_start_whose_record_fails_is_recorded_by_the_first_activity(caplog: pytest.LogCaptureFixture) -> None:
    context = TenantContext(uuid.uuid4())

    async def scenario(stack: Stack) -> tuple[str, list[str], list[str]]:
        async with database(API, pg_host="127.0.0.1", pg_port=1) as down:
            handle = await stack.start(context, starter=down, label="honest", wait_first=True)
        before = await stack.recorded(context)
        await handle.signal(ChainWorkflow.release)
        await handle.result()
        return handle.first_execution_run_id, before, await stack.recorded(context)

    first_run, before, after = with_stack(scenario)

    assert before == [] and after == [first_run]
    assert [label for label, _ in ran] == ["honest"]
    assert "the started run was not recorded" in caplog.text


@pytest.mark.parametrize("role", [API, INGEST])
def test_a_starter_may_only_insert_its_own_tenant_s_record(role: str) -> None:
    acme, other = TenantContext(uuid.uuid4()), TenantContext(uuid.uuid4())
    insert = text(
        "INSERT INTO platform.grant_runs (tenant_id, grant_digest, first_run_id, expires_at)"
        " VALUES (:tenant, :digest, 'forged', now())"
    )

    async def main() -> None:
        async with database(role) as work:
            async with work.transaction(acme) as connection:
                await connection.execute(insert, {"tenant": acme.tenant_id, "digest": bytes(32)})
            with pytest.raises(DBAPIError, match="row-level security"):
                async with work.transaction(acme) as connection:
                    await connection.execute(insert, {"tenant": other.tenant_id, "digest": bytes(32)})
            for statement in (
                "SELECT first_run_id FROM platform.grant_runs",
                "UPDATE platform.grant_runs SET first_run_id = 'forged'",
                "DELETE FROM platform.grant_runs",
            ):
                with pytest.raises(DBAPIError, match="permission denied"):
                    async with work.transaction(acme) as connection:
                        await connection.execute(text(statement))

    asyncio.run(main())


async def _input_of(client: Client, workflow_id: str) -> ChainInput:
    """The input a workflow started with, as someone with the namespace's history and the tenant's key reads it."""
    async for event in client.get_workflow_handle(workflow_id).fetch_history_events():
        if event.event_type == EventType.EVENT_TYPE_WORKFLOW_EXECUTION_STARTED:
            (payload,) = event.workflow_execution_started_event_attributes.input.payloads
            break
    else:
        raise AssertionError("no start event")
    converter = client.data_converter.with_context(WorkflowSerializationContext(client.namespace, workflow_id))
    (arg,) = await converter.decode([payload], [ChainInput])
    assert isinstance(arg, ChainInput)
    return arg
