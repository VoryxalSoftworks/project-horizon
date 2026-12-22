"""The worker's metrics and traces on the local stack's Temporal dev server (issue #171). Run `make up` first,
then `uv run --directory backend pytest -m integration`."""

from __future__ import annotations

import asyncio
import dataclasses
import threading
import uuid
from collections.abc import Iterator
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from opentelemetry import trace
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from temporalio import workflow
from temporalio.client import Client, WorkflowFailureError
from temporalio.runtime import Runtime
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from horizon.core.grants import TenantGrant, TenantGrants, tenant_grants_from_settings
from horizon.core.settings import load_settings
from horizon.core.temporal import connect, runtime_telemetry
from horizon.core.tenancy import TENANT_ID_ATTRIBUTE, TenantContext
from horizon.core.workflows.conventions import start_tenant_workflow, workflow_id
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.runs import GrantRuns, StartedRuns
from horizon.core.workflows.sample import SampleInput, SampleWorkflow, greet

pytestmark = pytest.mark.integration


@workflow.defn(name="test.broken")
class BrokenWorkflow:
    """Raises something that is not a failure of the workflow, so its workflow task fails."""

    @workflow.run
    async def run(self) -> None:
        raise RuntimeError("broken on purpose")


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
        interceptors=[TenantGrantInterceptor(grants(), memory_runs())],
    )


async def run_sample(client: Client, queue: str, context: TenantContext) -> None:
    handle = await start_tenant_workflow(
        client,
        grants(),
        unrecorded(),
        context,
        SampleWorkflow.run,
        lambda grant: SampleInput(grant=grant, subject="world"),
        kind="sample",
        key=uuid.uuid4().hex,
        task_queue=queue,
    )
    await handle.result()


@pytest.fixture
def collector() -> Iterator[tuple[str, list[bytes]]]:
    """A stand-in OTLP collector: its URL, and the metric requests it received."""
    bodies: list[bytes] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            bodies.append(self.rfile.read(int(self.headers["content-length"])))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", bodies
    finally:
        server.shutdown()
        server.server_close()


def exported(bodies: list[bytes]) -> Iterator[tuple[str, dict[str, str], list[float]]]:
    """Every exported data point: metric name, labels and, for a histogram, its bucket bounds."""
    for body in list(bodies):
        for resource in ExportMetricsServiceRequest.FromString(body).resource_metrics:
            for scope in resource.scope_metrics:
                for metric in scope.metrics:
                    for point in getattr(metric, metric.WhichOneof("data")).data_points:
                        labels = {a.key: a.value.string_value for a in point.attributes}
                        yield metric.name, labels, list(getattr(point, "explicit_bounds", []))


def otlp_runtime(endpoint: str) -> Runtime:
    """The worker's runtime, exporting every second instead of every minute."""
    telemetry = runtime_telemetry(load_settings().model_copy(update={"otlp_endpoint": endpoint}))
    assert telemetry.metrics is not None
    metrics = dataclasses.replace(telemetry.metrics, metric_periodicity=timedelta(seconds=1))
    return Runtime(telemetry=dataclasses.replace(telemetry, metrics=metrics))


def test_worker_metrics_carry_task_queue_and_namespace(collector: tuple[str, list[bytes]]) -> None:
    endpoint, bodies = collector
    queue = f"test-{uuid.uuid4().hex[:8]}"
    broken = f"{queue}-broken"

    async def scenario() -> None:
        client = await connect(load_settings(), runtime=otlp_runtime(endpoint))
        async with worker(client, queue):
            await run_sample(client, queue, TenantContext(uuid.uuid4()))
            # A grant replayed on another workflow: the activity fails.
            victim = TenantContext(uuid.uuid4())
            stolen = await grants().issue(victim, workflow_id(str(victim.tenant_id), "sample", "a"))
            with pytest.raises(WorkflowFailureError):
                await client.execute_workflow(
                    SampleWorkflow.run,
                    SampleInput(grant=stolen, subject="world"),
                    id=workflow_id(str(victim.tenant_id), "sample", uuid.uuid4().hex),  # payloads name a tenant
                    task_queue=queue,
                )
        async with Worker(
            client, task_queue=broken, workflows=[BrokenWorkflow], workflow_runner=UnsandboxedWorkflowRunner()
        ):
            broken_id = workflow_id(str(uuid.uuid4()), "broken", uuid.uuid4().hex)
            handle = await client.start_workflow(BrokenWorkflow.run, id=broken_id, task_queue=broken)
            await asyncio.sleep(3)  # long enough for the failed task to be exported
            await handle.terminate()

    asyncio.run(scenario())

    namespace = load_settings().temporal_namespace
    points = list(exported(bodies))
    seen = {(name, labels.get("task_queue")) for name, labels, _ in points if labels.get("namespace") == namespace}
    for name in (
        "temporal_worker_task_slots_used",
        "temporal_worker_task_slots_available",
        "temporal_activity_schedule_to_start_latency",
        "temporal_workflow_task_schedule_to_start_latency",
        "temporal_sticky_cache_size",
        "temporal_activity_execution_failed",
    ):
        assert (name, queue) in seen, name
    assert ("temporal_workflow_task_execution_failed", broken) in seen
    assert all(30 in bounds for name, _, bounds in points if name == "temporal_activity_schedule_to_start_latency")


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
