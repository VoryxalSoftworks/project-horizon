"""Starting the delivery workflow: the scheduler's side (ADR-0020). It runs under the API's identity, which issues the
grant from the due row's tenant context."""

from __future__ import annotations

from datetime import datetime, timedelta

from temporalio.client import Client
from temporalio.exceptions import WorkflowAlreadyStartedError

from horizon.core.grants import TenantGrants
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.conventions import is_running, start_tenant_workflow, workflow_id
from horizon.core.workflows.runs import StartedRuns
from horizon.modules.webhooks.domain.webhooks import RETENTION
from horizon.modules.webhooks.infrastructure import tables
from horizon.modules.webhooks.workflows.deliver import (
    BUDGET,
    WEBHOOK_ITEM,
    WEBHOOK_KIND,
    WEBHOOKS_TASK_QUEUE,
    DeliverInput,
    WebhookDeliveryWorkflow,
)

LOOK = timedelta(minutes=1)  # after a start, the scheduler looks again after this


async def start_due_webhooks(
    client: Client,
    grants: TenantGrants,
    runs: StartedRuns,
    unit_of_work: UnitOfWork,
    context: TenantContext,
    item_id: str,
    now: datetime,
) -> datetime | None:
    """The scheduler's starter for a `webhook-delivery` row: start the workflow when a delivery is due or one is past
    its retention, and say when to look again. None when the tenant has none left."""
    if item_id != WEBHOOK_ITEM:
        return None  # not a row the trigger writes: drop it
    async with unit_of_work.transaction(context) as connection:
        send_at, oldest = await tables.next_due(connection)
    if oldest is None:
        return None
    due_at = oldest + RETENTION if send_at is None else min(send_at, oldest + RETENTION)
    if due_at > now:
        return due_at
    if await is_running(client, workflow_id(str(context.tenant_id), WEBHOOK_KIND, WEBHOOK_ITEM)):
        return now + LOOK
    try:
        await start_tenant_workflow(
            client,
            grants,
            runs,
            context,
            WebhookDeliveryWorkflow.run,
            lambda grant: DeliverInput(grant=grant),
            kind=WEBHOOK_KIND,
            key=WEBHOOK_ITEM,
            task_queue=WEBHOOKS_TASK_QUEUE,
            ttl=BUDGET,
            execution_timeout=BUDGET,
            reuse_id=True,
        )
    except WorkflowAlreadyStartedError:
        pass  # another scheduler started it meanwhile: the next look starts it again if some is left
    return now + LOOK
