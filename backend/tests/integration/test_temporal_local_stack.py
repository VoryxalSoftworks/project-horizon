"""Workflows on the local stack's Temporal dev server, behind the worker's grant interceptor: the cross-tenant
cases of 08-multi-tenancy-and-security §4.4 for background jobs. Run `make up` first, then
`uv run --directory backend pytest -m integration`."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

import pytest
from temporalio.api.common.v1 import Payload, WorkflowType
from temporalio.api.enums.v1 import EventType
from temporalio.api.failure.v1 import Failure
from temporalio.api.history.v1 import HistoryEvent
from temporalio.api.taskqueue.v1 import TaskQueue
from temporalio.api.workflowservice.v1 import StartWorkflowExecutionRequest
from temporalio.client import Client, WorkflowFailureError
from temporalio.converter import WorkflowSerializationContext
from temporalio.exceptions import ActivityError, ApplicationError, WorkflowAlreadyStartedError
from temporalio.worker import Worker

from horizon.core.grants import TenantGrant, TenantGrants, tenant_grants_from_settings
from horizon.core.settings import load_settings
from horizon.core.temporal import connect
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.codec import ENCODING, TENANT
from horizon.core.workflows.conventions import TENANT_ID, start_tenant_workflow, workflow_id
from horizon.core.workflows.interceptor import REJECTED, TenantGrantInterceptor
from horizon.core.workflows.runs import GrantRuns, StartedRuns
from horizon.core.workflows.sample import SampleInput, SampleResult, SampleWorkflow, greet

pytestmark = pytest.mark.integration


def memory_runs() -> GrantRuns:
    """The run chain record in memory: these tests run no database. tests/migrations/test_grant_runs.py runs it
    in PostgreSQL."""
    owners: dict[bytes, str] = {}

    async def record(_context: TenantContext, _grant: TenantGrant, digest: bytes, chain: str) -> str:
        return owners.setdefault(digest, chain)

    return GrantRuns(record)


def unrecorded() -> StartedRuns:
    """The starter's record of the run it started: none here, as there is no database."""

    async def insert(_context: TenantContext, _grant: TenantGrant, _digest: bytes, _chain: str) -> None:
        return None

    return StartedRuns(insert)


def local_grants(clock: Callable[[], float] = time.time) -> TenantGrants:
    grants = tenant_grants_from_settings(load_settings())
    assert grants is not None
    return TenantGrants(grants._keys, grants._key_ref, clock=clock)


def with_worker(scenario: Callable[[Client, str], Awaitable[Any]]) -> Any:  # noqa: ANN401
    queue = f"test-{uuid.uuid4().hex[:8]}"

    async def run() -> Any:  # noqa: ANN401
        client = await connect(load_settings())
        interceptor = TenantGrantInterceptor(local_grants(), memory_runs())
        async with Worker(
            client, task_queue=queue, workflows=[SampleWorkflow], activities=[greet], interceptors=[interceptor]
        ):
            return await scenario(client, queue)

    return asyncio.run(run())


def rejection(failure: WorkflowFailureError) -> ApplicationError:
    assert isinstance(failure.cause, ActivityError)
    cause = failure.cause.cause
    assert isinstance(cause, ApplicationError)
    return cause


def test_sample_workflow_round_trip_binds_the_granted_tenant() -> None:
    context = TenantContext(uuid.uuid4())

    async def scenario(client: Client, queue: str) -> tuple[SampleResult, str | None]:
        handle = await start_tenant_workflow(
            client,
            local_grants(),
            unrecorded(),
            context,
            SampleWorkflow.run,
            lambda grant: SampleInput(grant=grant, subject="world"),
            kind="sample",
            key=uuid.uuid4().hex,
            task_queue=queue,
        )
        result = await handle.result()
        description = await handle.describe()
        return result, description.typed_search_attributes.get(TENANT_ID)

    result, searchable_tenant = with_worker(scenario)

    assert result == SampleResult(tenant_id=str(context.tenant_id), greeting="hello, world")
    assert searchable_tenant == str(context.tenant_id)


def _start_raw(client: Client, queue: str, arg: SampleInput, id_: str) -> Awaitable[Any]:
    # An attacker's start: any input, any id, no start_tenant_workflow.
    return client.execute_workflow(SampleWorkflow.run, arg, id=id_, task_queue=queue)


def test_a_grant_replayed_on_another_workflow_fails_once_without_retries() -> None:
    context = TenantContext(uuid.uuid4())

    async def scenario(client: Client, queue: str) -> ApplicationError:
        stolen = await local_grants().issue(context, workflow_id(str(context.tenant_id), "sample", "a"))
        other = workflow_id(str(context.tenant_id), "sample", uuid.uuid4().hex)
        with pytest.raises(WorkflowFailureError) as failed:
            await _start_raw(client, queue, SampleInput(grant=stolen, subject="x"), other)
        history = [event async for event in client.get_workflow_handle(other).fetch_history_events()]
        attempts = [e for e in history if e.HasField("activity_task_started_event_attributes")]
        assert [e.activity_task_started_event_attributes.attempt for e in attempts] == [1]  # no retries
        return rejection(failed.value)

    cause = with_worker(scenario)
    assert cause.type == REJECTED and cause.non_retryable


def test_a_grant_with_another_tenant_fails() -> None:
    victim = str(uuid.uuid4())

    async def scenario(client: Client, queue: str) -> ApplicationError:
        context = TenantContext(uuid.uuid4())
        mine = await local_grants().issue(context, workflow_id(str(context.tenant_id), "sample", "a"))
        forged_id = workflow_id(victim, "sample", uuid.uuid4().hex)
        forged = replace(mine, tenant_id=victim, workflow_id=forged_id)
        with pytest.raises(WorkflowFailureError) as failed:
            await _start_raw(client, queue, SampleInput(grant=forged, subject="x"), forged_id)
        return rejection(failed.value)

    assert with_worker(scenario).type == REJECTED


def test_an_expired_grant_fails() -> None:
    context = TenantContext(uuid.uuid4())

    async def scenario(client: Client, queue: str) -> ApplicationError:
        id_ = workflow_id(str(context.tenant_id), "sample", uuid.uuid4().hex)
        old = await local_grants(clock=lambda: time.time() - 2 * 86_400).issue(context, id_)
        with pytest.raises(WorkflowFailureError) as failed:
            await _start_raw(client, queue, SampleInput(grant=old, subject="x"), id_)
        return rejection(failed.value)

    assert with_worker(scenario).type == REJECTED


def test_a_workflow_id_runs_once() -> None:
    context = TenantContext(uuid.uuid4())
    key = uuid.uuid4().hex

    async def scenario(client: Client, queue: str) -> None:
        async def start() -> Any:  # noqa: ANN401
            return await start_tenant_workflow(
                client,
                local_grants(),
                unrecorded(),
                context,
                SampleWorkflow.run,
                lambda grant: SampleInput(grant=grant, subject="world"),
                kind="sample",
                key=key,
                task_queue=queue,
            )

        await (await start()).result()
        with pytest.raises(WorkflowAlreadyStartedError):
            await start()

    with_worker(scenario)


def test_a_grant_for_another_workflow_type_fails() -> None:
    context = TenantContext(uuid.uuid4())

    async def scenario(client: Client, queue: str) -> ApplicationError:
        # A grant issued for an `export` workflow, used to drive the `sample` workflow under that same id.
        id_ = workflow_id(str(context.tenant_id), "export", uuid.uuid4().hex)
        grant = await local_grants().issue(context, id_)
        with pytest.raises(WorkflowFailureError) as failed:
            await _start_raw(client, queue, SampleInput(grant=grant, subject="x"), id_)
        return rejection(failed.value)

    assert with_worker(scenario).type == REJECTED


async def _history(client: Client, workflow_id: str) -> list[HistoryEvent]:
    return [event async for event in client.get_workflow_handle(workflow_id).fetch_history_events()]


def test_temporal_stores_only_ciphertext() -> None:
    context = TenantContext(uuid.uuid4())
    secret = f"subject-{uuid.uuid4().hex}"

    async def scenario(client: Client, queue: str) -> tuple[SampleResult, bytes, Payload]:
        handle = await start_tenant_workflow(
            client,
            local_grants(),
            unrecorded(),
            context,
            SampleWorkflow.run,
            lambda grant: SampleInput(grant=grant, subject=secret),
            kind="sample",
            key=uuid.uuid4().hex,
            task_queue=queue,
        )
        result = await handle.result()
        events = await _history(client, handle.id)
        raw = b"".join(event.SerializeToString() for event in events)
        (started,) = [e for e in events if e.event_type == EventType.EVENT_TYPE_WORKFLOW_EXECUTION_STARTED]
        return result, raw, started.workflow_execution_started_event_attributes.input.payloads[0]

    result, history, payload = with_worker(scenario)

    assert result.greeting == f"hello, {secret}"  # the worker decrypts
    assert secret.encode() not in history  # the server never sees the input, the activity's, or the result
    assert b"hello" not in history and b"grant" not in history and b"mac" not in history
    assert payload.metadata["encoding"] == ENCODING
    assert payload.metadata[TENANT] == str(context.tenant_id).encode()


def test_failure_messages_reach_temporal_encrypted() -> None:
    context = TenantContext(uuid.uuid4())

    async def scenario(client: Client, queue: str) -> tuple[bytes, BaseException]:
        stolen = await local_grants().issue(context, workflow_id(str(context.tenant_id), "sample", "a"))
        other = workflow_id(str(context.tenant_id), "sample", uuid.uuid4().hex)
        with pytest.raises(WorkflowFailureError) as failed:
            await _start_raw(client, queue, SampleInput(grant=stolen, subject="x"), other)
        raw = b"".join(event.SerializeToString() for event in await _history(client, other))
        return raw, failed.value

    history, failure = with_worker(scenario)

    assert b"another workflow" not in history  # the message
    assert b"interceptor.py" not in history  # the stack trace; the error type, a fixed name, stays readable
    assert rejection(failure).type == REJECTED  # the client, through the codec, reads it all


def test_another_tenants_payload_never_reaches_a_workflow() -> None:
    acme, globex = TenantContext(uuid.uuid4()), TenantContext(uuid.uuid4())

    async def scenario(client: Client, queue: str) -> tuple[list[HistoryEvent], Failure, BaseException]:
        honest = await start_tenant_workflow(
            client,
            local_grants(),
            unrecorded(),
            acme,
            SampleWorkflow.run,
            lambda grant: SampleInput(grant=grant, subject="acme's input"),
            kind="sample",
            key=uuid.uuid4().hex,
            task_queue=queue,
        )
        await honest.result()
        (started,) = [
            e
            for e in await _history(client, honest.id)
            if e.event_type == EventType.EVENT_TYPE_WORKFLOW_EXECUTION_STARTED
        ]
        copied = started.workflow_execution_started_event_attributes.input
        # A raw start, past any codec: acme's ciphertext as the input of a workflow of globex.
        target = workflow_id(str(globex.tenant_id), "sample", uuid.uuid4().hex)
        await client.workflow_service.start_workflow_execution(
            StartWorkflowExecutionRequest(
                namespace=client.namespace,
                workflow_id=target,
                workflow_type=WorkflowType(name="sample"),
                task_queue=TaskQueue(name=queue),
                input=copied,
                request_id=str(uuid.uuid4()),
            )
        )
        try:
            async with asyncio.timeout(30):
                while True:
                    events = await _history(client, target)
                    if any(e.event_type == EventType.EVENT_TYPE_WORKFLOW_TASK_FAILED for e in events):
                        (failed, *_) = [e for e in events if e.event_type == EventType.EVENT_TYPE_WORKFLOW_TASK_FAILED]
                        failure = failed.workflow_task_failed_event_attributes.failure
                        # As globex's own worker reads it: through the codec, in its workflow's context.
                        context = WorkflowSerializationContext(namespace=client.namespace, workflow_id=target)
                        read = await client.data_converter.with_context(context).decode_failure(failure)
                        return events, failure, read
                    await asyncio.sleep(0.2)
        finally:
            await client.get_workflow_handle(target).terminate("test")

    events, failure, read = with_worker(scenario)

    assert "another tenant" not in failure.message  # encrypted for globex, whose workflow failed
    assert "another tenant" in str(read)
    assert not any(e.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED for e in events)
