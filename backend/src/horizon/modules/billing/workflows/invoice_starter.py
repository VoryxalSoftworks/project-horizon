"""Starting the monthly invoice workflow, under the API's identity: the scheduler, and the operator's last invoice."""

from __future__ import annotations

from datetime import UTC, datetime

from temporalio.client import Client, WorkflowHandle
from temporalio.exceptions import WorkflowAlreadyStartedError

from horizon.core.grants import TenantGrants
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.conventions import start_tenant_workflow
from horizon.core.workflows.runs import StartedRuns
from horizon.modules.billing.domain.invoices import next_invoice_start
from horizon.modules.billing.workflows.daily_usage import BILLING_TASK_QUEUE
from horizon.modules.billing.workflows.monthly_invoice import (
    INVOICE_BUDGET,
    MONTHLY_KIND,
    InvoiceInput,
    MonthlyInvoiceWorkflow,
)


async def start_invoices(
    client: Client, grants: TenantGrants, runs: StartedRuns, context: TenantContext, at: datetime
) -> WorkflowHandle[MonthlyInvoiceWorkflow, list[int]]:
    """Start the job for the time `at`, which is its key: the same time starts it once."""
    return await start_tenant_workflow(
        client,
        grants,
        runs,
        context,
        MonthlyInvoiceWorkflow.run,
        lambda grant: InvoiceInput(grant=grant),
        kind=MONTHLY_KIND,
        key=at.astimezone(UTC).strftime("%Y%m%dT%H%M%S.%f"),
        task_queue=BILLING_TASK_QUEUE,
        ttl=INVOICE_BUDGET,
    )


async def start_due_invoices(
    client: Client, grants: TenantGrants, runs: StartedRuns, context: TenantContext, due_at: datetime, now: datetime
) -> datetime:
    """The scheduler's starter for a `monthly-invoice` row. Says when the next start is due."""
    try:
        await start_invoices(client, grants, runs, context, due_at)
    except WorkflowAlreadyStartedError:
        pass
    return next_invoice_start(now)
