"""Asking for a forecast run through the API (#152). Light: the API checks the snapshot, records the request and
starts the workflow; the worker resolves the request into the run's manifest and registers the run."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit import api as audit
from horizon.modules.forecasting.domain.runs import RUN, RunRequest
from horizon.modules.ingestion import api as ingestion

StartRun = Callable[[TenantContext, RunRequest, UUID], Awaitable[UUID]]


async def request_run(
    connection: AsyncConnection,
    unit_of_work: UnitOfWork,
    start: StartRun,
    context: TenantContext,
    request: RunRequest,
    run_id: UUID,
    *,
    actor: audit.Actor,
) -> UUID:
    """Start the run `run_id` for `request` and record who asked, in `connection`'s transaction. Raises for a
    snapshot the tenant does not have (`demand_snapshot_not_found`), before anything starts."""
    await ingestion.get_snapshot(unit_of_work, context, request.snapshot_id)
    details = {"scope": request.scope, "snapshot_id": str(request.snapshot_id), "as_of": request.as_of.isoformat()}
    await audit.record(
        connection, context.tenant_id, actor, "forecast_run.requested", target=(RUN, run_id), details=details
    )
    return await start(context, request, run_id)
