"""Starting the purchase calculations that nobody asked for: the scheduler's side (issue #553)."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from temporalio.client import Client

from horizon.core.grants import TenantGrants
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.conventions import TenantWorkflows, is_running, workflow_id
from horizon.core.workflows.runs import StartedRuns
from horizon.modules.inventory.application.automatic import advance
from horizon.modules.inventory.domain.automatic import START_ITEM
from horizon.modules.inventory.workflows.replenishment import REPLENISHMENT_KIND
from horizon.modules.inventory.workflows.replenishment_starter import start_replenishment
from horizon.modules.planning import api as planning


async def start_due_replenishment(
    client: Client,
    grants: TenantGrants,
    runs: StartedRuns,
    unit_of_work: UnitOfWork,
    context: TenantContext,
    item_id: str,
    now: datetime,
) -> datetime | None:
    """Start the tenant's purchase calculation if one is wanted and may start, and say when to look again."""
    if item_id != START_ITEM:
        return None  # not a row that the trigger writes: drop it
    workflows = TenantWorkflows(client, grants, runs)

    async def start(tenant: TenantContext, calculation_id: UUID) -> None:
        # No grant for a start that Temporal would refuse: while a calculation runs, there is a look every 2 minutes.
        if not await is_running(client, workflow_id(str(tenant.tenant_id), REPLENISHMENT_KIND, str(calculation_id))):
            await start_replenishment(workflows, tenant, calculation_id)

    find_plan = planning.published_plan(unit_of_work, workflows)
    return await advance(unit_of_work, context, now, find_plan=find_plan, start=start)
