"""Starting the weekly retention pass of frozen plans (issue #463): the scheduler's side."""

from __future__ import annotations

from datetime import datetime

from temporalio.client import Client
from temporalio.exceptions import WorkflowAlreadyStartedError

from horizon.core.grants import TenantGrants
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.conventions import TenantScoped, start_tenant_workflow
from horizon.core.workflows.projection_queue import PROJECTION_TASK_QUEUE
from horizon.core.workflows.runs import StartedRuns
from horizon.modules.planning.domain.plan_retention import PLAN_RETENTION_AT, PLAN_RETENTION_KIND
from horizon.modules.planning.workflows.plan_retention import PLAN_RETENTION_BUDGET, PlanRetentionWorkflow


async def start_due_plan_retention(
    client: Client, grants: TenantGrants, runs: StartedRuns, context: TenantContext, due_at: datetime, now: datetime
) -> datetime:
    """Start the week's pass, and say when the next one is due. Starting a week again starts nothing."""
    try:
        await start_tenant_workflow(
            client,
            grants,
            runs,
            context,
            PlanRetentionWorkflow.run,
            lambda grant: TenantScoped(grant=grant),
            kind=PLAN_RETENTION_KIND,
            key=due_at.date().isoformat(),
            task_queue=PROJECTION_TASK_QUEUE,
            ttl=PLAN_RETENTION_BUDGET,
        )
    except WorkflowAlreadyStartedError:
        pass
    return PLAN_RETENTION_AT.next_after(now)
