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
from temporalio.client import Client, WorkflowFailureError
from temporalio.exceptions import ActivityError, ApplicationError, WorkflowAlreadyStartedError
from temporalio.worker import Worker

from horizon.core.grants import TenantGrant, TenantGrants, tenant_grants_from_settings
from horizon.core.settings import load_settings
from horizon.core.temporal import connect
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.conventions import TENANT_ID, start_tenant_workflow, workflow_id
from horizon.core.workflows.interceptor import REJECTED, TenantGrantInterceptor
from horizon.core.workflows.runs import GrantRuns
from horizon.core.workflows.sample import SampleInput, SampleResult, SampleWorkflow, greet

pytestmark = pytest.mark.integration


def memory_runs() -> GrantRuns:
    """The run chain record in memory: these tests run no database. tests/migrations/test_grant_runs.py runs it
    in PostgreSQL."""
    owners: dict[bytes, str] = {}

    async def record(_context: TenantContext, _grant: TenantGrant, digest: bytes, chain: str) -> str:
        return owners.setdefault(digest, chain)

    return GrantRuns(record)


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
