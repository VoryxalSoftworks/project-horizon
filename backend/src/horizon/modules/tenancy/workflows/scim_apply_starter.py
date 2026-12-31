"""Starting `scim_apply` for a tenant whose directory changed somebody's access: the scheduler's side (issue #134).
Imports nothing heavy."""

from __future__ import annotations

from datetime import datetime, timedelta

from temporalio.client import Client
from temporalio.exceptions import WorkflowAlreadyStartedError

from horizon.core.grants import TenantGrants
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.conventions import TenantScoped, is_running, start_tenant_workflow, workflow_id
from horizon.core.workflows.runs import StartedRuns
from horizon.modules.tenancy.domain.scim import SCIM_ITEM, SCIM_KIND
from horizon.modules.tenancy.infrastructure import scim_groups_table, scim_table
from horizon.modules.tenancy.workflows.member_change import IDENTITY_TASK_QUEUE
from horizon.modules.tenancy.workflows.scim_apply import SCIM_BUDGET, ScimApplyWorkflow

LOOK = timedelta(minutes=1)  # after a start, the scheduler looks again after this


async def start_due_scim(
    client: Client,
    grants: TenantGrants,
    runs: StartedRuns,
    unit_of_work: UnitOfWork,
    context: TenantContext,
    item_id: str,
    now: datetime,
) -> datetime | None:
    """The scheduler's starter for a `scim-apply` row: start the workflow while something is left to make, and say when
    to look again. None once nothing is, which ends the row until the next change."""
    if item_id != SCIM_ITEM:
        return None  # not a row the API writes: drop it
    async with unit_of_work.transaction(context) as connection:
        due = await scim_table.anything_due(connection) or await scim_groups_table.anything_to_change(connection)
    if not due:
        return None
    if await is_running(client, workflow_id(str(context.tenant_id), SCIM_KIND, SCIM_ITEM)):
        return now + LOOK
    try:
        await start_tenant_workflow(
            client,
            grants,
            runs,
            context,
            ScimApplyWorkflow.run,
            lambda grant: TenantScoped(grant=grant),
            kind=SCIM_KIND,
            key=SCIM_ITEM,
            task_queue=IDENTITY_TASK_QUEUE,
            ttl=SCIM_BUDGET,
            execution_timeout=SCIM_BUDGET,
            reuse_id=True,
        )
    except WorkflowAlreadyStartedError:
        pass  # another scheduler started it meanwhile
    return now + LOOK
