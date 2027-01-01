"""Starting and cancelling forecast runs: the API's side of the workflow. Only the API's identity may start
workflows, and it issues the grant from a verified tenant context (ADR-0016).

Light: the workflow is started by its type name (`RUN_KIND`), so the API imports neither the workflow nor its
steps, which need the `ml` group."""

from __future__ import annotations

from uuid import UUID

from temporalio.client import Client
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode

from horizon.core.grants import TenantGrants
from horizon.core.http.errors import WorkflowsUnavailable
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.conventions import is_running, start_tenant_workflow, workflow_id
from horizon.core.workflows.runs import StartedRuns
from horizon.modules.forecasting.domain.run_places import RunIsOver, RunPlace
from horizon.modules.forecasting.domain.runs import RunManifest, RunNotRunning, RunRequest
from horizon.modules.forecasting.workflows.run_input import (
    FORECAST_COMPUTE_QUEUE,
    FORECAST_TASK_QUEUE,
    RUN_BUDGET,
    RUN_KIND,
    RunInput,
    manifest_json,
    request_json,
)

_UNREACHABLE = (RPCStatusCode.UNAVAILABLE, RPCStatusCode.DEADLINE_EXCEEDED)


async def start_forecast_run(
    client: Client,
    grants: TenantGrants,
    runs: StartedRuns,
    context: TenantContext,
    manifest: RunManifest | RunRequest,
    place: RunPlace,
    *,
    requested_by: str | None = None,
    task_queue: str = FORECAST_TASK_QUEUE,
    compute_queue: str = FORECAST_COMPUTE_QUEUE,
) -> UUID:
    """Start the run of `place` now and return its id. Only `run_places.start_in_place` calls it, in the transaction
    that took the place. Starting a run id again starts nothing: the run that has it goes on, or `RunIsOver` is raised.
    A `RunRequest` (the API's) is resolved into the manifest by the worker when it registers the run. `requested_by` is
    the user to tell how the run ended."""
    fields = (
        {"request": request_json(manifest)}
        if isinstance(manifest, RunRequest)
        else {"manifest": manifest_json(manifest)}
    )
    run_id = place.run_id
    try:
        try:
            await start_tenant_workflow(
                client,
                grants,
                runs,
                context,
                RUN_KIND,
                lambda grant: RunInput(
                    grant=grant,
                    run_id=str(run_id),
                    compute_queue=compute_queue,
                    segments=True,
                    requested_by=requested_by or "",
                    max_series=place.max_series,
                    **fields,
                ),
                kind=RUN_KIND,
                key=str(run_id),
                task_queue=task_queue,
                ttl=RUN_BUDGET,
            )
        except WorkflowAlreadyStartedError:
            if not await is_running(client, workflow_id(str(context.tenant_id), RUN_KIND, str(run_id))):
                raise RunIsOver from None
    except RPCError as exc:
        if exc.status in _UNREACHABLE:
            raise WorkflowsUnavailable("background work cannot be started now; try again") from None
        raise
    return run_id


async def cancel_forecast_run(client: Client, context: TenantContext, run_id: UUID) -> None:
    """Ask the run to stop; asking again is the same request. The workflow marks it `cancelled` unless it completed
    first. The id is built from the caller's tenant, so a tenant cannot cancel another's run. Raises `RunNotRunning`
    when the run has no workflow any more."""
    handle = client.get_workflow_handle(workflow_id(str(context.tenant_id), RUN_KIND, str(run_id)))
    try:
        await handle.cancel()
    except RPCError as exc:
        if exc.status is RPCStatusCode.NOT_FOUND:
            raise RunNotRunning("the run has ended") from None
        if exc.status in _UNREACHABLE:
            raise WorkflowsUnavailable("background work cannot be reached now; try again") from None
        raise
