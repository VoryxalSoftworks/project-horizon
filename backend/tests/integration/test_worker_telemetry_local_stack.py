"""The worker's metrics and traces on the local stack's Temporal dev server (issue #171). Run `make up` first,
then `uv run --directory backend pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from temporalio import workflow
from temporalio.client import Client, WorkflowFailureError
from temporalio.runtime import MetricBuffer, Runtime, TelemetryConfig
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from horizon.core.grants import TenantGrants, tenant_grants_from_settings
from horizon.core.settings import load_settings
from horizon.core.temporal import connect
from horizon.core.tenancy import TENANT_ID_ATTRIBUTE, TenantContext
from horizon.core.workflows.conventions import start_tenant_workflow
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.sample import SampleInput, SampleWorkflow, greet

pytestmark = pytest.mark.integration


@workflow.defn(name="test.broken")
class BrokenWorkflow:
    """Raises something that is not a failure of the workflow, so its workflow task fails."""

    @workflow.run
    async def run(self) -> None:
        raise RuntimeError("broken on purpose")


def grants() -> TenantGrants:
    built = tenant_grants_from_settings(load_settings())
    assert built is not None
    return built


def worker(client: Client, queue: str) -> Worker:
    return Worker(
        client,
        task_queue=queue,
        workflows=[SampleWorkflow],
        activities=[greet],
        interceptors=[TenantGrantInterceptor(grants())],
    )


async def run_sample(client: Client, queue: str, context: TenantContext) -> None:
    handle = await start_tenant_workflow(
        client,
        grants(),
        context,
        SampleWorkflow.run,
        lambda grant: SampleInput(grant=grant, subject="world"),
        kind="sample",
        key=uuid.uuid4().hex,
        task_queue=queue,
    )
    await handle.result()


def test_worker_metrics_carry_task_queue_and_namespace() -> None:
    queue = f"test-{uuid.uuid4().hex[:8]}"
    broken = f"{queue}-broken"
    buffer = MetricBuffer(100_000)

    async def scenario() -> None:
        client = await connect(load_settings(), runtime=Runtime(telemetry=TelemetryConfig(metrics=buffer)))
        async with worker(client, queue):
            await run_sample(client, queue, TenantContext(uuid.uuid4()))
            # A grant issued for another workflow: the activity fails.
            stolen = await grants().issue(TenantContext(uuid.uuid4()), "t-other:sample:x")
            with pytest.raises(WorkflowFailureError):
                await client.execute_workflow(
                    SampleWorkflow.run,
                    SampleInput(grant=stolen, subject="world"),
                    id=f"test-{uuid.uuid4().hex}",
                    task_queue=queue,
                )
        async with Worker(
            client, task_queue=broken, workflows=[BrokenWorkflow], workflow_runner=UnsandboxedWorkflowRunner()
        ):
            handle = await client.start_workflow(BrokenWorkflow.run, id=f"test-{uuid.uuid4().hex}", task_queue=broken)
            await asyncio.sleep(2)
            await handle.terminate()

    asyncio.run(scenario())

    namespace = load_settings().temporal_namespace
    seen: set[tuple[str, Any]] = {
        (update.metric.name, update.attributes.get("task_queue"))
        for update in buffer.retrieve_updates()
        if update.attributes.get("namespace") == namespace
    }
    for name in (
        "temporal_worker_task_slots_used",
        "temporal_worker_task_slots_available",
        "temporal_activity_schedule_to_start_latency",
        "temporal_workflow_task_schedule_to_start_latency",
        "temporal_sticky_cache_size",
        "temporal_activity_execution_failed",
    ):
        assert (name, queue) in seen or name == "temporal_sticky_cache_size", name
    assert ("temporal_workflow_task_execution_failed", broken) in seen
    assert any(name == "temporal_sticky_cache_size" for name, _ in seen)


def test_one_trace_from_start_to_activity(spans: InMemorySpanExporter) -> None:
    queue = f"test-{uuid.uuid4().hex[:8]}"
    context = TenantContext(uuid.uuid4())

    async def scenario() -> int:
        client = await connect(load_settings())
        async with worker(client, queue):
            with trace.get_tracer("test").start_as_current_span("request") as request:
                await run_sample(client, queue, context)
            return request.get_span_context().trace_id

    trace_id = asyncio.run(scenario())

    finished = {span.name: span for span in spans.get_finished_spans()}
    for name in ("StartWorkflow:sample", "RunWorkflow:sample", "RunActivity:sample.greet"):
        assert finished[name].context.trace_id == trace_id, name
    assert finished["RunActivity:sample.greet"].attributes[TENANT_ID_ATTRIBUTE] == str(context.tenant_id)
