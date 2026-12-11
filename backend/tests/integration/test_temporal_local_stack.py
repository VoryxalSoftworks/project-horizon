"""The sample workflow round trip on the local stack's Temporal dev server. Run `make up` first, then
`uv run --directory backend pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid

import pytest
from temporalio.worker import Worker

from horizon.core.settings import load_settings
from horizon.core.temporal import connect
from horizon.core.workflows.conventions import TENANT_ID, start_tenant_workflow
from horizon.core.workflows.sample import SampleInput, SampleResult, SampleWorkflow, greet

pytestmark = pytest.mark.integration


def test_sample_workflow_round_trip_carries_the_tenant() -> None:
    tenant = str(uuid.uuid4())
    queue = f"test-{uuid.uuid4().hex[:8]}"

    async def scenario() -> tuple[SampleResult, str | None]:
        client = await connect(load_settings())
        async with Worker(client, task_queue=queue, workflows=[SampleWorkflow], activities=[greet]):
            handle = await start_tenant_workflow(
                client,
                SampleWorkflow.run,
                SampleInput(tenant_id=tenant, subject="world"),
                kind="sample",
                key=uuid.uuid4().hex,
                task_queue=queue,
            )
            result = await handle.result()
            description = await handle.describe()
        return result, description.typed_search_attributes.get(TENANT_ID)

    result, searchable_tenant = asyncio.run(scenario())

    assert result == SampleResult(tenant_id=tenant, greeting="hello, world")
    assert searchable_tenant == tenant
