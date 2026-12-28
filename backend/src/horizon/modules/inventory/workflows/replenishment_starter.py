"""Starting a purchase calculation: the API's side."""

from __future__ import annotations

import asyncio
from uuid import UUID

from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode

from horizon.core.http.errors import WorkflowsUnavailable
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.conventions import TenantWorkflows, start_tenant_workflow
from horizon.core.workflows.projection_queue import PROJECTION_TASK_QUEUE
from horizon.modules.inventory.workflows.replenishment import (
    REPLENISHMENT_BUDGET,
    REPLENISHMENT_KIND,
    ReplenishmentInput,
    ReplenishmentWorkflow,
)

START_SECONDS = 2  # the most a request waits for Temporal
_UNREACHABLE = (RPCStatusCode.UNAVAILABLE, RPCStatusCode.DEADLINE_EXCEEDED, RPCStatusCode.RESOURCE_EXHAUSTED)


async def start_replenishment(workflows: TenantWorkflows, context: TenantContext, calculation_id: UUID) -> None:
    """Start the calculation, unless it is running; one that has ended does nothing. Raises WorkflowsUnavailable."""
    try:
        async with asyncio.timeout(START_SECONDS):
            await start_tenant_workflow(
                workflows.client,
                workflows.grants,
                workflows.runs,
                context,
                ReplenishmentWorkflow.run,
                lambda grant: ReplenishmentInput(grant=grant, calculation_id=str(calculation_id)),
                kind=REPLENISHMENT_KIND,
                key=str(calculation_id),
                task_queue=PROJECTION_TASK_QUEUE,
                ttl=REPLENISHMENT_BUDGET,
                reuse_id=True,  # one whose workflow was lost is asked for again
            )
    except WorkflowAlreadyStartedError:
        pass
    except TimeoutError:
        raise WorkflowsUnavailable("background work cannot be started now; try again") from None
    except RPCError as error:
        if error.status in _UNREACHABLE:
            raise WorkflowsUnavailable("background work cannot be started now; try again") from None
        raise
