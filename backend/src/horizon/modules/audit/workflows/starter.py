"""Starting the daily audit workflow: the scheduler's side (ADR-0020). It runs under the API's identity, which
issues the grant from the due row's tenant context."""

from __future__ import annotations

from datetime import UTC, datetime

from temporalio.client import Client
from temporalio.exceptions import WorkflowAlreadyStartedError

from horizon.core.grants import TenantGrants
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.conventions import start_tenant_workflow
from horizon.core.workflows.runs import StartedRuns
from horizon.modules.audit.domain.schedule import AUDIT_ITEM, AUDIT_KIND, next_daily_audit
from horizon.modules.audit.workflows.daily_audit import (
    AUDIT_BUDGET,
    AUDIT_TASK_QUEUE,
    AuditInput,
    DailyAuditWorkflow,
)


async def start_due_audit(
    client: Client,
    grants: TenantGrants,
    runs: StartedRuns,
    context: TenantContext,
    item_id: str,
    due_at: datetime,
    now: datetime,
    *,
    task_queue: str = AUDIT_TASK_QUEUE,
) -> datetime | None:
    """The scheduler's starter for a `daily-audit` row: start the run of `due_at`'s day, and say when the next is
    due. Starting a day again starts nothing: its workflow goes on, or has finished."""
    if item_id != AUDIT_ITEM:
        return None  # not a row the enrolment writes: drop it
    try:
        await start_tenant_workflow(
            client,
            grants,
            runs,
            context,
            DailyAuditWorkflow.run,
            lambda grant: AuditInput(grant=grant),
            kind=AUDIT_KIND,
            key=due_at.astimezone(UTC).date().isoformat(),
            task_queue=task_queue,
            ttl=AUDIT_BUDGET,
            execution_timeout=AUDIT_BUDGET,  # a run that waits longer stops before its grant does
        )
    except WorkflowAlreadyStartedError:
        pass
    return next_daily_audit(now)
