"""Starting a policy simulation: the API's side."""

from __future__ import annotations

import asyncio
from uuid import UUID

from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode

from horizon.core.http.errors import WorkflowsUnavailable
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.conventions import TenantWorkflows, start_tenant_workflow
from horizon.modules.inventory.workflows.simulation import (
    SIMULATION_BUDGET,
    SIMULATION_KIND,
    SIMULATION_TASK_QUEUE,
    PolicySimulationWorkflow,
    SimulationInput,
)

START_SECONDS = 2  # the most a request waits for Temporal
_UNREACHABLE = (RPCStatusCode.UNAVAILABLE, RPCStatusCode.DEADLINE_EXCEEDED, RPCStatusCode.RESOURCE_EXHAUSTED)


async def start_simulation(workflows: TenantWorkflows, context: TenantContext, simulation_id: UUID) -> None:
    """Start the simulation, unless it is running; one that has ended does nothing. Raises WorkflowsUnavailable."""
    try:
        async with asyncio.timeout(START_SECONDS):
            await start_tenant_workflow(
                workflows.client,
                workflows.grants,
                workflows.runs,
                context,
                PolicySimulationWorkflow.run,
                lambda grant: SimulationInput(grant=grant, simulation_id=str(simulation_id)),
                kind=SIMULATION_KIND,
                key=str(simulation_id),
                task_queue=SIMULATION_TASK_QUEUE,
                ttl=SIMULATION_BUDGET,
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
