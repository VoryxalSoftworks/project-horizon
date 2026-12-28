"""Starting the freeze of a published plan and the daily comparison of the frozen ones (issue #32): the scheduler's
side."""

from __future__ import annotations

from datetime import datetime, timedelta
from uuid import UUID

from temporalio.client import Client
from temporalio.exceptions import WorkflowAlreadyStartedError

from horizon.core.grants import TenantGrants
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.conventions import TenantScoped, start_tenant_workflow
from horizon.core.workflows.projection_queue import PROJECTION_TASK_QUEUE
from horizon.core.workflows.runs import StartedRuns
from horizon.modules.planning.application.versions import get_version
from horizon.modules.planning.domain.errors import PlanVersionNotFound
from horizon.modules.planning.domain.fva import ACCURACY_AT, ACCURACY_KIND, FREEZE_KIND
from horizon.modules.planning.domain.versions import PlanStatus
from horizon.modules.planning.workflows.accuracy import ACCURACY_BUDGET, PlanAccuracyWorkflow
from horizon.modules.planning.workflows.freeze import PlanFreezeInput, PlanFreezeWorkflow

LOOK_AGAIN = timedelta(hours=1)  # after a start, to see that the version froze


async def start_due_freeze(
    client: Client,
    grants: TenantGrants,
    runs: StartedRuns,
    unit_of_work: UnitOfWork,
    context: TenantContext,
    version_id: str,
    due_at: datetime,
    now: datetime,
) -> datetime | None:
    """Start the freeze of a version that is still published, and look again later. None when it is not any more."""
    try:
        version = await get_version(unit_of_work, context, UUID(version_id))
    except PlanVersionNotFound:
        return None
    if version.status is not PlanStatus.PUBLISHED:
        return None
    try:
        await start_tenant_workflow(
            client,
            grants,
            runs,
            context,
            PlanFreezeWorkflow.run,
            lambda grant: PlanFreezeInput(grant=grant, plan_version_id=version_id),
            kind=FREEZE_KIND,
            key=f"{version_id}.{int(due_at.timestamp())}",
            task_queue=PROJECTION_TASK_QUEUE,
        )
    except WorkflowAlreadyStartedError:
        pass
    return now + LOOK_AGAIN


async def start_due_accuracy(
    client: Client, grants: TenantGrants, runs: StartedRuns, context: TenantContext, due_at: datetime, now: datetime
) -> datetime:
    """Start the day's comparison, and say when the next one is due. Starting a day again starts nothing."""
    try:
        await start_tenant_workflow(
            client,
            grants,
            runs,
            context,
            PlanAccuracyWorkflow.run,
            lambda grant: TenantScoped(grant=grant),
            kind=ACCURACY_KIND,
            key=due_at.date().isoformat(),
            task_queue=PROJECTION_TASK_QUEUE,
            ttl=ACCURACY_BUDGET,
        )
    except WorkflowAlreadyStartedError:
        pass
    return ACCURACY_AT.next_after(now)
