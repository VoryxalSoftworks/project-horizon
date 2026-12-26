"""Starting the mail workflow: the scheduler's side (ADR-0020). It runs under the API's identity, which issues the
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
from horizon.modules.notifications.domain.notices import RETENTION
from horizon.modules.notifications.infrastructure import tables
from horizon.modules.notifications.workflows.mail import (
    BUDGET,
    MAIL_ITEM,
    MAIL_KIND,
    NOTIFICATIONS_TASK_QUEUE,
    MailInput,
    NotificationMailWorkflow,
)

LOOK = timedelta(minutes=1)  # after a start, the scheduler looks again after this


async def start_due_mail(
    client: Client,
    grants: TenantGrants,
    runs: StartedRuns,
    unit_of_work: UnitOfWork,
    context: TenantContext,
    item_id: str,
    now: datetime,
) -> datetime | None:
    """The scheduler's starter for a `notification-mail` row: start the workflow when mail is due or a notice is past
    its retention, and say when to look again. None when the tenant has no notice left."""
    if item_id != MAIL_ITEM:
        return None  # not a row the trigger writes: drop it
    async with unit_of_work.transaction(context) as connection:
        mail_at, oldest = await tables.next_due(connection)
    if oldest is None:
        return None
    due_at = oldest + RETENTION if mail_at is None else min(mail_at, oldest + RETENTION)
    if due_at > now:
        return due_at
    if await is_running(client, workflow_id(str(context.tenant_id), MAIL_KIND, MAIL_ITEM)):
        return now + LOOK
    try:
        await start_tenant_workflow(
            client,
            grants,
            runs,
            context,
            NotificationMailWorkflow.run,
            lambda grant: MailInput(grant=grant),
            kind=MAIL_KIND,
            key=MAIL_ITEM,
            task_queue=NOTIFICATIONS_TASK_QUEUE,
            ttl=BUDGET,
            execution_timeout=BUDGET,
            reuse_id=True,
        )
    except WorkflowAlreadyStartedError:
        pass  # another scheduler started it meanwhile: the next look starts it again if some is left
    return now + LOOK
