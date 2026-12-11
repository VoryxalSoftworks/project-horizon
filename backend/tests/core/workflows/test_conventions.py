"""Workflow and activity conventions (coding-standards "Workflows"), shown by the sample workflow."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from dataclasses import dataclass, field, replace
from typing import Any

import pytest
from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment
from temporalio.worker import ExecuteActivityInput

from horizon.core.grants import TenantGrant, TenantGrants
from horizon.core.logging import configure_logging
from horizon.core.platform.local_keys import LocalKeyService
from horizon.core.tenancy import TenantContext, current_tenant
from horizon.core.workflows.conventions import TENANT_ID, TenantScoped, start_tenant_workflow, workflow_id
from horizon.core.workflows.interceptor import REJECTED, TenantGrantInterceptor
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

    async def start_workflow(self, run: object, arg: object, **kwargs: Any) -> str:
        self.calls.append({"run": run, "arg": arg, **kwargs})
        return "handle"


def start(build: Any) -> dict[str, Any]:  # noqa: ANN401 - the test's own builder
    client = _RecordingClient()
    asyncio.run(
        start_tenant_workflow(
            client,  # type: ignore[arg-type]
            GRANTS,
            CONTEXT,
            SampleWorkflow.run,
            build,
            kind="sample",
            key="run-1",
            task_queue="q",
        )
    )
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


# The interceptor, run the way the worker runs it: inside an activity context, around the activity.


def run_activity(arg: object, *, workflow: str, grants: TenantGrants = GRANTS) -> Any:  # noqa: ANN401
    environment = ActivityEnvironment()
    environment.info = replace(environment.info, workflow_id=workflow, workflow_type="sample")

    class _Next:
        async def execute_activity(self, input: ExecuteActivityInput) -> Any:  # noqa: ANN401
            return await input.fn(*input.args)

    interceptor = TenantGrantInterceptor(grants).intercept_activity(_Next())  # type: ignore[arg-type]
    call = ExecuteActivityInput(fn=greet, args=[arg], executor=None, headers={})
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

            interceptor = TenantGrantInterceptor(GRANTS).intercept_activity(_Next())  # type: ignore[arg-type]
            call = ExecuteActivityInput(fn=greet, args=[arg], executor=None, headers={})
            return await environment.run(interceptor.execute_activity, call)  # type: ignore[no-any-return]

        return list(await asyncio.gather(*(one(c) for c in contexts)))

    results = asyncio.run(all_at_once())

    assert [r.tenant_id for r in results] == [str(c.tenant_id) for c in contexts]


def test_a_grant_is_a_plain_payload() -> None:
    # Temporal's JSON converter carries it: plain fields only.
    grant = asyncio.run(GRANTS.issue(CONTEXT, f"t-{TENANT}:sample:run-1"))
    assert set(vars(grant)) == {"version", "tenant_id", "workflow_id", "issued_at", "expires_at", "mac"}
    assert isinstance(grant, TenantGrant)
