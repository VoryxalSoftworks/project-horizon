"""Starting the projection workflows (issue #281): the scheduler's weekly retention pass and the operator's re-drive;
and the weekly retention pass of the runs themselves (issue #463). All run under the API's identity, which issues the
grant from the tenant context."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from temporalio.client import Client
from temporalio.exceptions import WorkflowAlreadyStartedError

from horizon.core.grants import TenantGrants
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.conventions import TenantScoped, start_tenant_workflow
from horizon.core.workflows.projection_queue import PROJECTION_TASK_QUEUE
from horizon.core.workflows.runs import StartedRuns
from horizon.modules.forecasting.domain.retention import RETENTION_KIND, next_weekly_start
from horizon.modules.forecasting.domain.run_retention import RUN_RETENTION_AT, RUN_RETENTION_KIND
from horizon.modules.forecasting.workflows.forecast_run import ProjectInput
from horizon.modules.forecasting.workflows.retention import (
    REDRIVE_BUDGET,
    REDRIVE_KIND,
    RETENTION_BUDGET,
    ProjectionRedriveWorkflow,
    ProjectionRetentionWorkflow,
    RetentionInput,
)
from horizon.modules.forecasting.workflows.run_retention import RUN_RETENTION_BUDGET, RunRetentionWorkflow


async def start_due_retention(
    client: Client, grants: TenantGrants, runs: StartedRuns, context: TenantContext, due_at: datetime, now: datetime
) -> datetime:
    """The scheduler's starter for a `projection-retention` row: prune as of `due_at`, and say when the next pass
    is due. Starting a week again starts nothing: its workflow goes on, or has finished."""
    try:
        await start_tenant_workflow(
            client,
            grants,
            runs,
            context,
            ProjectionRetentionWorkflow.run,
            lambda grant: RetentionInput(grant=grant, now=due_at.isoformat()),
            kind=RETENTION_KIND,
            key=due_at.date().isoformat(),
            task_queue=PROJECTION_TASK_QUEUE,
            ttl=RETENTION_BUDGET,
        )
    except WorkflowAlreadyStartedError:
        pass
    return next_weekly_start(now)


async def start_due_run_retention(
    client: Client, grants: TenantGrants, runs: StartedRuns, context: TenantContext, due_at: datetime, now: datetime
) -> datetime:
    """Start the week's pass, and say when the next one is due. Starting a week again starts nothing."""
    try:
        await start_tenant_workflow(
            client,
            grants,
            runs,
            context,
            RunRetentionWorkflow.run,
            lambda grant: TenantScoped(grant=grant),
            kind=RUN_RETENTION_KIND,
            key=due_at.date().isoformat(),
            task_queue=PROJECTION_TASK_QUEUE,
            ttl=RUN_RETENTION_BUDGET,
        )
    except WorkflowAlreadyStartedError:
        pass
    return RUN_RETENTION_AT.next_after(now)


async def start_redrive(
    client: Client, grants: TenantGrants, runs: StartedRuns, context: TenantContext, run_id: UUID, *, now: datetime
) -> str:
    """Start the re-drive of the run's load; returns the workflow's id. Each re-drive is a workflow of its own
    (`<run>.<time>`), so a run can be re-driven again after one failed; two at once are safe, the load being
    idempotent."""
    handle = await start_tenant_workflow(
        client,
        grants,
        runs,
        context,
        ProjectionRedriveWorkflow.run,
        lambda grant: ProjectInput(grant=grant, run_id=str(run_id)),
        kind=REDRIVE_KIND,
        key=f"{run_id}.{now:%Y%m%dT%H%M%S}",
        task_queue=PROJECTION_TASK_QUEUE,
        ttl=REDRIVE_BUDGET,
    )
    return handle.id
