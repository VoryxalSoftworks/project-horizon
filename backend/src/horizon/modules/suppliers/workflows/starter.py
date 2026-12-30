"""Starting the module's workflows: the scheduler's side (issue #145). The rows of `core.due_work` are written by the
triggers of the tables, so nothing is lost while Temporal is down. Imports nothing heavy."""

from __future__ import annotations

from datetime import datetime, timedelta

from temporalio.client import Client
from temporalio.exceptions import WorkflowAlreadyStartedError

from horizon.core.grants import TenantGrants
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.conventions import TenantScoped, is_running, start_tenant_workflow, workflow_id
from horizon.core.workflows.projection_queue import PROJECTION_TASK_QUEUE
from horizon.core.workflows.runs import StartedRuns
from horizon.modules.suppliers.domain.work import ACCESS_KIND, ALL, COPIES_KIND
from horizon.modules.suppliers.infrastructure import tables
from horizon.modules.suppliers.workflows.work import WORK_BUDGET, SupplierAccessWorkflow, SupplierCopiesWorkflow
from horizon.modules.tenancy.api import IDENTITY_TASK_QUEUE

LOOK = timedelta(minutes=1)  # after a start, the scheduler looks again after this


async def start_due_access(
    client: Client,
    grants: TenantGrants,
    runs: StartedRuns,
    unit_of_work: UnitOfWork,
    context: TenantContext,
    item_id: str,
    now: datetime,
) -> datetime | None:
    """The scheduler's starter for a `supplier-access` row. Without anything to do it says when the next access ends by
    itself; None without one, until somebody is invited."""
    if item_id != ALL:
        return None  # not a row the trigger writes: drop it
    async with unit_of_work.transaction(context) as connection:
        if await tables.next_step(connection) is None:
            later = (await tables.next_retry(connection), await tables.next_end(connection))
            return min((each for each in later if each is not None), default=None)
    await _start(client, grants, runs, context, SupplierAccessWorkflow, ACCESS_KIND, IDENTITY_TASK_QUEUE)
    return now + LOOK


async def start_due_copies(
    client: Client,
    grants: TenantGrants,
    runs: StartedRuns,
    unit_of_work: UnitOfWork,
    context: TenantContext,
    item_id: str,
    now: datetime,
) -> datetime | None:
    """The scheduler's starter for a `supplier-copies` row. Without a copy to prepare it says when the numbers of the
    next old one go; None without one."""
    if item_id != ALL:
        return None
    async with unit_of_work.transaction(context) as connection:
        waiting, later = await tables.copies_due(connection)
    if not waiting:
        return later
    await _start(client, grants, runs, context, SupplierCopiesWorkflow, COPIES_KIND, PROJECTION_TASK_QUEUE)
    return now + LOOK


async def _start(
    client: Client,
    grants: TenantGrants,
    runs: StartedRuns,
    context: TenantContext,
    kind_of: type[SupplierAccessWorkflow] | type[SupplierCopiesWorkflow],
    kind: str,
    task_queue: str,
) -> None:
    if await is_running(client, workflow_id(str(context.tenant_id), kind, ALL)):
        return
    try:
        await start_tenant_workflow(
            client,
            grants,
            runs,
            context,
            kind_of.run,
            lambda grant: TenantScoped(grant=grant),
            kind=kind,
            key=ALL,
            task_queue=task_queue,
            ttl=WORK_BUDGET,
            execution_timeout=WORK_BUDGET,
            reuse_id=True,
        )
    except WorkflowAlreadyStartedError:
        pass  # another scheduler started it meanwhile
