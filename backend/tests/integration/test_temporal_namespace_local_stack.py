"""Each test run gets its own Temporal namespace on the local dev server, so two runs against one stack (two
worktrees, two sessions) never pick up each other's workflows. Run `make up` first, then
`uv run --directory backend pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta

import pytest
from temporalio import activity, workflow
from temporalio.api.operatorservice.v1 import ListSearchAttributesRequest
from temporalio.api.workflowservice.v1 import DescribeNamespaceRequest
from temporalio.worker import Worker

from horizon.core.settings import load_settings
from horizon.core.temporal import connect
from horizon.core.workflows.conventions import TENANT_ID, workflow_id

pytestmark = pytest.mark.integration

ANOTHER_RUN = "default"  # where every run registered its workers before each run had a namespace of its own


@activity.defn(name="whose")
async def this_run(_: str) -> str:
    return "this run"


@activity.defn(name="whose")
async def another_run(_: str) -> str:
    return "another run"


@workflow.defn(sandboxed=False)
class WhoseWorkflow:
    @workflow.run
    async def run(self) -> str:
        result: str = await workflow.execute_activity(
            "whose", "?", result_type=str, start_to_close_timeout=timedelta(seconds=10)
        )
        return result


def test_a_run_uses_its_own_namespace_with_the_tenant_search_attribute() -> None:
    namespace = load_settings().temporal_namespace
    assert namespace is not None and namespace != ANOTHER_RUN

    async def custom_attributes() -> set[str]:
        client = await connect(load_settings())
        described = await client.workflow_service.describe_namespace(DescribeNamespaceRequest(namespace=namespace))
        assert described.namespace_info.name == namespace
        listed = await client.operator_service.list_search_attributes(ListSearchAttributesRequest(namespace=namespace))
        return set(listed.custom_attributes)

    assert TENANT_ID.name in asyncio.run(custom_attributes())


def test_a_worker_of_another_run_on_the_same_task_queue_never_takes_this_runs_workflows() -> None:
    tenant = str(uuid.uuid4())  # the payload codec refuses a workflow whose id names no tenant
    queue = "horizon-shared-queue"  # a fixed name, as the modules' task queues are

    async def scenario() -> list[str]:
        settings = load_settings()
        ours = await connect(settings)
        theirs = await connect(settings.model_copy(update={"temporal_namespace": ANOTHER_RUN}))
        async with (
            Worker(theirs, task_queue=queue, workflows=[WhoseWorkflow], activities=[another_run]),
            Worker(ours, task_queue=queue, workflows=[WhoseWorkflow], activities=[this_run]),
        ):
            runs = (
                ours.execute_workflow(WhoseWorkflow.run, id=workflow_id(tenant, "whose", str(n)), task_queue=queue)
                for n in range(5)
            )
            return list(await asyncio.gather(*runs))

    assert asyncio.run(scenario()) == ["this run"] * 5
