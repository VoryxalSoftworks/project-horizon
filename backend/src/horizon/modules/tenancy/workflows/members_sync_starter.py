"""Starting the daily comparison of members, and enrolling a tenant in it (issue #511): the scheduler's side. Imports
nothing heavy."""

from __future__ import annotations

from datetime import datetime

from temporalio.client import Client
from temporalio.exceptions import WorkflowAlreadyStartedError

from horizon.core.grants import TenantGrants
from horizon.core.schedules import enrol_due
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.conventions import TenantScoped, start_tenant_workflow
from horizon.core.workflows.runs import StartedRuns
from horizon.modules.tenancy.domain.members_sync import SYNC_ITEM, SYNC_KIND, next_sync, sync_day
from horizon.modules.tenancy.workflows.member_change import IDENTITY_TASK_QUEUE
from horizon.modules.tenancy.workflows.members_sync import SYNC_BUDGET, MembersSyncWorkflow


async def enroll_members_sync(unit_of_work: UnitOfWork, context: TenantContext, *, now: datetime) -> datetime:
    """Make the tenant's comparison due at its next time, and return when. Safe to repeat."""
    due = next_sync(context.tenant_id, now)
    async with unit_of_work.transaction(context) as connection:
        await enrol_due(connection, context.tenant_id, SYNC_KIND, SYNC_ITEM, due)
    return due


async def start_due_members_sync(
    client: Client, grants: TenantGrants, runs: StartedRuns, context: TenantContext, due_at: datetime, now: datetime
) -> datetime:
    """The scheduler's starter for a `members-sync` row: start the comparison of the day `due_at` is in, and say when
    the next is due. Starting a day again starts nothing."""
    try:
        await start_tenant_workflow(
            client,
            grants,
            runs,
            context,
            MembersSyncWorkflow.run,
            lambda grant: TenantScoped(grant=grant),
            kind=SYNC_KIND,
            key=sync_day(due_at).isoformat(),
            task_queue=IDENTITY_TASK_QUEUE,
            ttl=SYNC_BUDGET,
        )
    except WorkflowAlreadyStartedError:
        pass
    return next_sync(context.tenant_id, now)
