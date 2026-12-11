"""Workflow and activity conventions (coding-standards "Workflows"), shown by the sample workflow."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from dataclasses import dataclass, field
from typing import Any

import pytest
from temporalio.testing import ActivityEnvironment

from horizon.core.logging import configure_logging
from horizon.core.workflows.conventions import TENANT_ID, TenantScoped, start_tenant_workflow, workflow_id
from horizon.core.workflows.sample import SampleInput, SampleWorkflow, greet

TENANT = str(uuid.uuid4())


def test_the_workflow_id_names_the_tenant() -> None:
    assert workflow_id(TENANT, "sample", "run-1") == f"t-{TENANT}:sample:run-1"


@pytest.mark.parametrize(("kind", "key"), [("Sample", "x"), ("sample", "a:b"), ("sample", ""), ("", "x")])
def test_workflow_id_parts_are_restricted(kind: str, key: str) -> None:
    with pytest.raises(ValueError):
        workflow_id(TENANT, kind, key)


def test_the_tenant_id_must_be_a_uuid() -> None:
    with pytest.raises(ValueError, match="tenant_id"):
        TenantScoped(tenant_id="acme")


def test_every_workflow_input_carries_the_tenant() -> None:
    assert issubclass(SampleInput, TenantScoped)


@dataclass
class _RecordingClient:
    calls: list[dict[str, Any]] = field(default_factory=list)

    async def start_workflow(self, run: object, arg: object, **kwargs: Any) -> str:
        self.calls.append({"run": run, "arg": arg, **kwargs})
        return "handle"


def test_starting_a_workflow_sets_its_id_and_tenant_search_attribute() -> None:
    client = _RecordingClient()
    sample = SampleInput(tenant_id=TENANT, subject="world")

    asyncio.run(
        start_tenant_workflow(client, SampleWorkflow.run, sample, kind="sample", key="run-1", task_queue="q")  # type: ignore[arg-type]
    )

    (call,) = client.calls
    assert call["id"] == f"t-{TENANT}:sample:run-1"
    assert call["task_queue"] == "q"
    assert call["arg"] is sample
    assert call["search_attributes"].get(TENANT_ID) == TENANT


def _json_lines(output: str) -> list[dict[str, Any]]:
    lines = [json.loads(line) for line in output.splitlines() if line.startswith("{")]
    return [line for line in lines if line["logger"].startswith("horizon")]


def test_the_activity_logs_carry_the_tenant(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging(level="INFO", environment="test")  # the production handler, as the worker installs it

    result = asyncio.run(ActivityEnvironment().run(greet, SampleInput(tenant_id=TENANT, subject="world")))

    assert result == "hello, world"
    lines = _json_lines(capsys.readouterr().out)
    assert lines, "the activity logged nothing"
    assert all(line["tenant_id"] == TENANT for line in lines)
    assert all("world" not in json.dumps(line) for line in lines)  # business values never reach logs


def test_logs_outside_a_tenant_scope_carry_no_tenant(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging(level="INFO", environment="test")
    logging.getLogger("horizon.test").info("no tenant here")

    (line,) = _json_lines(capsys.readouterr().out)
    assert "tenant_id" not in line


def test_the_tenant_is_gone_after_the_activity(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging(level="INFO", environment="test")
    asyncio.run(ActivityEnvironment().run(greet, SampleInput(tenant_id=TENANT, subject="world")))
    logging.getLogger("horizon.test").info("after the activity")

    last = _json_lines(capsys.readouterr().out)[-1]
    assert last["message"] == "after the activity"
    assert "tenant_id" not in last


def test_concurrent_activities_keep_their_own_tenant(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging(level="INFO", environment="test")
    tenants = [str(uuid.uuid4()) for _ in range(8)]

    async def all_at_once() -> list[str]:
        runs = (ActivityEnvironment().run(greet, SampleInput(tenant_id=t, subject=t[:4])) for t in tenants)
        return list(await asyncio.gather(*runs))

    results = asyncio.run(all_at_once())

    assert results == [f"hello, {t[:4]}" for t in tenants]
    logged = [line["tenant_id"] for line in _json_lines(capsys.readouterr().out)]
    assert sorted(logged) == sorted(tenants)  # one line per activity, each with its own tenant


def test_the_retry_policy_rides_out_a_failover() -> None:
    from horizon.core.workflows.conventions import RETRY_POLICY

    assert RETRY_POLICY.maximum_interval is not None and RETRY_POLICY.maximum_attempts > 1
    delay, waited = RETRY_POLICY.initial_interval, 0.0
    for _ in range(RETRY_POLICY.maximum_attempts - 1):
        waited += delay.total_seconds()
        delay = min(delay * RETRY_POLICY.backoff_coefficient, RETRY_POLICY.maximum_interval)

    assert waited >= 180  # a database or Temporal failover takes up to a minute or two
