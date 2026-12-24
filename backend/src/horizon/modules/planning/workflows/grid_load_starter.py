"""Starting the load of a plan version for the grid: the API's side."""

from __future__ import annotations

import asyncio
from uuid import UUID

from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode

from horizon.core.http.errors import WorkflowsUnavailable
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.conventions import TenantWorkflows, start_tenant_workflow
from horizon.core.workflows.projection_queue import PROJECTION_TASK_QUEUE
from horizon.modules.planning.workflows.grid_load import (
    GRID_LOAD_BUDGET,
    GRID_LOAD_KIND,
    GridLoadInput,
    PlanGridLoadWorkflow,
)

START_SECONDS = 2  # the most a request waits for Temporal
_UNREACHABLE = (RPCStatusCode.UNAVAILABLE, RPCStatusCode.DEADLINE_EXCEEDED, RPCStatusCode.RESOURCE_EXHAUSTED)


async def start_grid_load(workflows: TenantWorkflows | None, context: TenantContext, plan_version_id: UUID) -> None:
    """Start the load, unless it is running. Raises WorkflowsUnavailable."""
    if workflows is None:
        raise WorkflowsUnavailable("background work cannot be started here")
    try:
        async with asyncio.timeout(START_SECONDS):
            await start_tenant_workflow(
                workflows.client,
                workflows.grants,
                workflows.runs,
                context,
                PlanGridLoadWorkflow.run,
                lambda grant: GridLoadInput(grant=grant, plan_version_id=str(plan_version_id)),
                kind=GRID_LOAD_KIND,
                key=str(plan_version_id),
                task_queue=PROJECTION_TASK_QUEUE,
                ttl=GRID_LOAD_BUDGET,
                reuse_id=True,  # one that failed is asked for again
            )
    except WorkflowAlreadyStartedError:
        pass
    except TimeoutError:
        raise WorkflowsUnavailable("background work cannot be started now; try again") from None
    except RPCError as error:
        if error.status in _UNREACHABLE:
            raise WorkflowsUnavailable("background work cannot be started now; try again") from None
        raise
