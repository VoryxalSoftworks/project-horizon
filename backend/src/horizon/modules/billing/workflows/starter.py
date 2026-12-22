"""Starting the daily usage workflow: the scheduler's side (ADR-0020). It runs under the API's identity, which
issues the grant from the due row's tenant context."""

from __future__ import annotations

from datetime import date, datetime

from temporalio.client import Client
from temporalio.exceptions import WorkflowAlreadyStartedError

from horizon.core.grants import TenantGrants
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.conventions import start_tenant_workflow
from horizon.core.workflows.runs import StartedRuns
from horizon.modules.billing.domain.usage import metered_day, next_daily_start
from horizon.modules.billing.workflows.daily_usage import (
    BILLING_TASK_QUEUE,
    USAGE_BUDGET,
    USAGE_KIND,
    DailyUsageWorkflow,
    UsageInput,
)


async def start_daily_usage(
    client: Client,
    grants: TenantGrants,
    runs: StartedRuns,
    context: TenantContext,
    day: date,
    *,
    task_queue: str = BILLING_TASK_QUEUE,
) -> None:
    """Start the count of `day`. Starting a day again starts nothing: its workflow goes on, or has finished."""
    try:
        await start_tenant_workflow(
            client,
            grants,
            runs,
            context,
            DailyUsageWorkflow.run,
            lambda grant: UsageInput(grant=grant, day=day.isoformat()),
            kind=USAGE_KIND,
            key=day.isoformat(),
            task_queue=task_queue,
            ttl=USAGE_BUDGET,
        )
    except WorkflowAlreadyStartedError:
        pass


async def start_due_usage(
    client: Client, grants: TenantGrants, runs: StartedRuns, context: TenantContext, due_at: datetime, now: datetime
) -> datetime:
    """The scheduler's starter for a `daily-usage` row: count the day before `due_at`, and say when the next
    start is due."""
    await start_daily_usage(client, grants, runs, context, metered_day(due_at))
    return next_daily_start(now)
