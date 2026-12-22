"""Starting an export's workflow: the API's side (issue #151). Imports nothing heavy."""

from __future__ import annotations

from uuid import UUID

from temporalio.client import Client
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode

from horizon.core.grants import TenantGrants
from horizon.core.http.errors import WorkflowsUnavailable
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.conventions import start_tenant_workflow
from horizon.core.workflows.runs import StartedRuns
from horizon.modules.forecasting.workflows.export import (
    EXPORT_BUDGET,
    EXPORT_KIND,
    EXPORT_TASK_QUEUE,
    ExportInput,
    ForecastExportWorkflow,
)

_UNREACHABLE = (RPCStatusCode.UNAVAILABLE, RPCStatusCode.DEADLINE_EXCEEDED)


async def start_export(
    client: Client,
    grants: TenantGrants,
    runs: StartedRuns,
    context: TenantContext,
    export_id: UUID,
    *,
    task_queue: str = EXPORT_TASK_QUEUE,
) -> None:
    """Start making the export. Starting the same export again starts nothing: its workflow goes on, or ended."""
    try:
        await start_tenant_workflow(
            client,
            grants,
            runs,
            context,
            ForecastExportWorkflow.run,
            lambda grant: ExportInput(grant=grant, export_id=str(export_id)),
            kind=EXPORT_KIND,
            key=str(export_id),
            task_queue=task_queue,
            ttl=EXPORT_BUDGET,
        )
    except WorkflowAlreadyStartedError:
        pass
    except RPCError as exc:
        if exc.status in _UNREACHABLE:
            raise WorkflowsUnavailable("background work cannot be started now; try again") from None
        raise
