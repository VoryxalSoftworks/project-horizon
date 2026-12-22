"""Workflow and activity conventions (coding-standards "Workflows"), shown by the sample workflow."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field, replace
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from temporalio.api.common.v1 import Payload
from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy
from temporalio.contrib.opentelemetry import TracingInterceptor
from temporalio.exceptions import ApplicationError, WorkflowAlreadyStartedError
from temporalio.testing import ActivityEnvironment
from temporalio.worker import ExecuteActivityInput

from horizon.core.grants import TenantGrant, TenantGrants
from horizon.core.logging import configure_logging
from horizon.core.platform.local_keys import LocalKeyService
from horizon.core.tenancy import TENANT_ID_ATTRIBUTE, TenantContext, current_tenant
from horizon.core.workflows.conventions import TENANT_ID, TenantScoped, start_tenant_workflow, workflow_id
from horizon.core.workflows.interceptor import REJECTED, RUN_CHAIN, TenantGrantInterceptor
from horizon.core.workflows.runs import GrantRuns, StartedRuns, grant_key
from horizon.core.workflows.sample import SampleInput, SampleResult, SampleWorkflow, greet

CONTEXT = TenantContext(uuid.uuid4())
TENANT = str(CONTEXT.tenant_id)
GRANTS = TenantGrants(LocalKeyService(os.urandom(32)), "grants")


def test_the_workflow_id_names_the_tenant() -> None:
    assert workflow_id(TENANT, "sample", "run-1") == f"t-{TENANT}:sample:run-1"


@pytest.mark.parametrize(("kind", "key"), [("Sample", "x"), ("sample", "a:b"), ("sample", ""), ("", "x")])
def test_workflow_id_parts_are_restricted(kind: str, key: str) -> None:
    with pytest.raises(ValueError):
        workflow_id(TENANT, kind, key)


def test_an_input_carries_a_grant_not_a_tenant_id() -> None:
    with pytest.raises(TypeError, match="grant"):
        TenantScoped(grant={"tenant_id": TENANT})  # type: ignore[arg-type]
    assert issubclass(SampleInput, TenantScoped)


@dataclass
class _RecordingClient:
    calls: list[dict[str, Any]] = field(default_factory=list)

    async def start_workflow(self, run: object, arg: object, **kwargs: Any) -> SimpleNamespace:
        self.calls.append({"run": run, "arg": arg, **kwargs})
        return SimpleNamespace(first_execution_run_id="first-run")


async def _unrecorded(_context: TenantContext, _grant: TenantGrant, _digest: bytes, _chain: str) -> None:
    return None


def start(build: Any, runs: StartedRuns | None = None) -> dict[str, Any]:  # noqa: ANN401 - the test's own builder
    client = _RecordingClient()
    handle = asyncio.run(
        start_tenant_workflow(
            client,  # type: ignore[arg-type]
            GRANTS,
            runs or StartedRuns(_unrecorded),
            CONTEXT,
            SampleWorkflow.run,
            build,
            kind="sample",
            key="run-1",
            task_queue="q",
        )
    )
    assert handle.first_execution_run_id == "first-run"
    (call,) = client.calls
    return call


def test_starting_a_workflow_issues_a_grant_for_its_exact_id() -> None:
    call = start(lambda grant: SampleInput(grant=grant, subject="world"))

    assert call["id"] == f"t-{TENANT}:sample:run-1"
    assert call["task_queue"] == "q"
    assert call["search_attributes"].get(TENANT_ID) == TENANT
    assert call["arg"].grant.workflow_id == call["id"]
    assert asyncio.run(GRANTS.verify(call["arg"].grant, workflow_id=call["id"])) == CONTEXT


def test_a_workflow_id_runs_once() -> None:
    call = start(lambda grant: SampleInput(grant=grant, subject="world"))

    assert call["id_reuse_policy"] is WorkflowIDReusePolicy.REJECT_DUPLICATE
    assert call["id_conflict_policy"] is WorkflowIDConflictPolicy.FAIL


def test_the_input_must_carry_the_issued_grant() -> None:
    other = asyncio.run(GRANTS.issue(CONTEXT, f"t-{TENANT}:sample:other"))
    with pytest.raises(ValueError, match="grant"):
        start(lambda _grant: SampleInput(grant=other, subject="world"))


def test_a_start_records_the_run_it_started() -> None:
    recorded: list[tuple[TenantContext, bytes, str]] = []

    async def insert(context: TenantContext, _grant: TenantGrant, digest: bytes, chain: str) -> None:
        recorded.append((context, digest, chain))

    call = start(lambda grant: SampleInput(grant=grant, subject="world"), StartedRuns(insert))

    assert recorded == [(CONTEXT, grant_key(call["arg"].grant), "first-run")]


def test_a_refused_start_records_nothing() -> None:
    class Refusing:
        async def start_workflow(self, *_: object, **__: object) -> None:
            raise WorkflowAlreadyStartedError("id", "sample")

    async def insert(*_: object) -> None:
        raise AssertionError("recorded a run that did not start")

    with pytest.raises(WorkflowAlreadyStartedError):
        asyncio.run(
            start_tenant_workflow(
                Refusing(),  # type: ignore[arg-type]
                GRANTS,
                StartedRuns(insert),
                CONTEXT,
                SampleWorkflow.run,
                lambda grant: SampleInput(grant=grant, subject="world"),
                kind="sample",
                key="run-1",
                task_queue="q",
            )
        )


def test_a_record_that_fails_leaves_the_start_and_names_no_tenant(caplog: pytest.LogCaptureFixture) -> None:
    async def insert(*_: object) -> None:
        raise ConnectionError(f"no database for {TENANT}")

    with caplog.at_level(logging.WARNING):
        start(lambda grant: SampleInput(grant=grant, subject="world"), StartedRuns(insert))

    (record,) = [r for r in caplog.records if r.name == "horizon.workflows.grants"]
    assert record.error == "ConnectionError"  # type: ignore[attr-defined]
    assert TENANT not in str(record.__dict__)


def test_a_record_that_hangs_does_not_hold_the_start() -> None:
    async def insert(*_: object) -> None:
        await asyncio.Event().wait()

    began = time.monotonic()
    start(lambda grant: SampleInput(grant=grant, subject="world"), StartedRuns(insert, timeout=timedelta(seconds=0.05)))

    assert time.monotonic() - began < 5


# The interceptor, run the way the worker runs it: inside an activity context, around the activity.


def memory_runs() -> GrantRuns:
    owners: dict[bytes, str] = {}

    async def record(_context: TenantContext, _grant: TenantGrant, digest: bytes, chain: str) -> str:
        return owners.setdefault(digest, chain)

    return GrantRuns(record)


def chain(first_run_id: str = "chain-a") -> dict[str, Payload]:
    # As the workflow side of the interceptor stamps it.
    return {RUN_CHAIN: Payload(metadata={"encoding": b"binary/plain"}, data=first_run_id.encode())}


def run_activity(
    arg: object,
    *,
    workflow: str,
    grants: TenantGrants = GRANTS,
    headers: dict[str, Payload] | None = None,
    runs: GrantRuns | None = None,
    tracing: TracingInterceptor | None = None,
) -> Any:  # noqa: ANN401
    environment = ActivityEnvironment()
    environment.info = replace(
        environment.info, workflow_id=workflow, workflow_type="sample", activity_type="sample.greet"
    )

    class _Next:
        async def execute_activity(self, input: ExecuteActivityInput) -> Any:  # noqa: ANN401
            return await input.fn(*input.args)

    interceptor = TenantGrantInterceptor(grants, runs or memory_runs()).intercept_activity(_Next())  # type: ignore[arg-type]
    if tracing is not None:  # outermost, as the worker orders the client's interceptors before its own
        interceptor = tracing.intercept_activity(interceptor)
    call = ExecuteActivityInput(fn=greet, args=[arg], executor=None, headers=chain() if headers is None else headers)
    return asyncio.run(environment.run(interceptor.execute_activity, call))


def sample(workflow: str = f"t-{TENANT}:sample:run-1") -> SampleInput:
    return SampleInput(grant=asyncio.run(GRANTS.issue(CONTEXT, workflow)), subject="world")


def test_the_activity_runs_bound_to_the_verified_tenant() -> None:
    assert run_activity(sample(), workflow=f"t-{TENANT}:sample:run-1") == SampleResult(TENANT, "hello, world")
    assert current_tenant() is None  # unbound once the activity ends


def test_a_grant_for_another_workflow_fails_without_retries() -> None:
    with pytest.raises(ApplicationError) as rejected:
        run_activity(sample(), workflow=f"t-{TENANT}:sample:run-2")

    assert rejected.value.type == REJECTED and rejected.value.non_retryable
    assert TENANT not in str(rejected.value)  # no values in errors


def test_an_input_without_a_grant_fails() -> None:
    with pytest.raises(ApplicationError) as rejected:
        run_activity({"tenant_id": TENANT, "subject": "world"}, workflow=f"t-{TENANT}:sample:run-1")
    assert rejected.value.type == REJECTED


def test_an_activity_without_a_run_chain_fails() -> None:
    with pytest.raises(ApplicationError) as rejected:
        run_activity(sample(), workflow=f"t-{TENANT}:sample:run-1", headers={})
    assert rejected.value.type == REJECTED and rejected.value.non_retryable


def test_a_grant_runs_only_in_its_first_run_chain() -> None:
    runs = memory_runs()
    arg = sample()
    run_activity(arg, workflow=f"t-{TENANT}:sample:run-1", runs=runs)
    run_activity(arg, workflow=f"t-{TENANT}:sample:run-1", runs=runs)  # a retry, or after continue-as-new

    with pytest.raises(ApplicationError) as rejected:  # a new start of the same id, with a copy of the grant
        run_activity(arg, workflow=f"t-{TENANT}:sample:run-1", headers=chain("chain-b"), runs=runs)
    assert rejected.value.type == REJECTED and rejected.value.non_retryable
    assert "another run" in str(rejected.value)


def test_a_tampered_tenant_fails() -> None:
    other = str(uuid.uuid4())
    good = sample()
    forged = replace(good.grant, tenant_id=other, workflow_id=f"t-{other}:sample:run-1")

    with pytest.raises(ApplicationError):
        run_activity(replace(good, grant=forged), workflow=forged.workflow_id)


def _json_lines(output: str) -> list[dict[str, Any]]:
    lines = [json.loads(line) for line in output.splitlines() if line.startswith("{")]
    return [line for line in lines if line["logger"].startswith("horizon")]


def test_the_activity_logs_carry_the_verified_tenant(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging(level="INFO", environment="test")  # the production handler, as the worker installs it

    run_activity(sample(), workflow=f"t-{TENANT}:sample:run-1")
    logging.getLogger("horizon.test").info("after the activity")

    lines = _json_lines(capsys.readouterr().out)
    *during, after = lines
    assert during and all(line["tenant_id"] == TENANT for line in during)
    assert all("world" not in json.dumps(line) for line in lines)  # business values never reach logs
    assert "tenant_id" not in after


def test_a_rejection_is_logged_without_values(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging(level="INFO", environment="test")

    with pytest.raises(ApplicationError):
        run_activity(sample(), workflow=f"t-{TENANT}:sample:run-2")

    (line,) = [line for line in _json_lines(capsys.readouterr().out) if line["message"] == "tenant grant rejected"]
    assert TENANT not in json.dumps(line) and "tenant_id" not in line


def test_concurrent_activities_keep_their_own_tenant() -> None:
    contexts = [TenantContext(uuid.uuid4()) for _ in range(8)]

    runs = memory_runs()

    async def all_at_once() -> list[SampleResult]:
        async def one(context: TenantContext) -> SampleResult:
            workflow = f"t-{context.tenant_id}:sample:run-1"
            arg = SampleInput(grant=await GRANTS.issue(context, workflow), subject="x")
            environment = ActivityEnvironment()
            environment.info = replace(environment.info, workflow_id=workflow, workflow_type="sample")

            class _Next:
                async def execute_activity(self, input: ExecuteActivityInput) -> Any:  # noqa: ANN401
                    await asyncio.sleep(0)  # let the others interleave
                    return await input.fn(*input.args)

            interceptor = TenantGrantInterceptor(GRANTS, runs).intercept_activity(_Next())  # type: ignore[arg-type]
            call = ExecuteActivityInput(fn=greet, args=[arg], executor=None, headers=chain())
            return await environment.run(interceptor.execute_activity, call)  # type: ignore[no-any-return]

        return list(await asyncio.gather(*(one(c) for c in contexts)))

    results = asyncio.run(all_at_once())

    assert [r.tenant_id for r in results] == [str(c.tenant_id) for c in contexts]


def test_a_grant_is_a_plain_payload() -> None:
    # Temporal's JSON converter carries it: plain fields only.
    grant = asyncio.run(GRANTS.issue(CONTEXT, f"t-{TENANT}:sample:run-1"))
    assert set(vars(grant)) == {"version", "tenant_id", "workflow_id", "issued_at", "expires_at", "mac"}
    assert isinstance(grant, TenantGrant)


# Tracing, chained as on the worker: the SDK's interceptor around the grant interceptor.


def traced_start(tracing: TracingInterceptor) -> tuple[dict[str, Any], int]:
    """The headers a start carries when a request starts a workflow, and that request's trace id."""

    class _Sent:
        async def start_workflow(self, input: Any) -> Any:  # noqa: ANN401
            return input.headers

    start_input = SimpleNamespace(workflow="sample", id=f"t-{TENANT}:sample:run-1", headers={}, start_signal=None)
    client = tracing.intercept_client(_Sent())  # type: ignore[arg-type]
    with trace.get_tracer("test").start_as_current_span("request") as request:
        headers = asyncio.run(client.start_workflow(start_input))  # type: ignore[arg-type]
    return headers, request.get_span_context().trace_id  # type: ignore[return-value]


def activity_span(spans: InMemorySpanExporter) -> Any:  # noqa: ANN401 - ReadableSpan
    (span,) = [span for span in spans.get_finished_spans() if span.name == "RunActivity:sample.greet"]
    return span


def test_the_trace_runs_from_the_starter_to_the_activity(spans: InMemorySpanExporter) -> None:
    tracing = TracingInterceptor()
    headers, trace_id = traced_start(tracing)

    run_activity(sample(), workflow=f"t-{TENANT}:sample:run-1", headers={**headers, **chain()}, tracing=tracing)

    assert activity_span(spans).context.trace_id == trace_id


def test_the_activity_span_carries_the_verified_tenant(spans: InMemorySpanExporter) -> None:
    run_activity(sample(), workflow=f"t-{TENANT}:sample:run-1", tracing=TracingInterceptor())

    assert activity_span(spans).attributes[TENANT_ID_ATTRIBUTE] == TENANT


def test_a_rejected_grant_leaves_no_tenant_on_the_span(spans: InMemorySpanExporter) -> None:
    with pytest.raises(ApplicationError):
        run_activity(sample(), workflow=f"t-{TENANT}:sample:run-2", tracing=TracingInterceptor())

    assert TENANT_ID_ATTRIBUTE not in activity_span(spans).attributes
