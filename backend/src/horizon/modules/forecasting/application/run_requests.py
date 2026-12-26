"""Asking for a forecast run through the API (#152). Light: the API checks the snapshot, then records the request
and starts the workflow; the worker resolves the request into the run's manifest and registers the run."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit import api as audit
from horizon.modules.forecasting.domain.runs import RUN, RunRequest
from horizon.modules.ingestion import api as ingestion

# The last argument is the user who asks, None for an API key.
StartRun = Callable[[TenantContext, RunRequest, UUID, str | None], Awaitable[UUID]]


async def check_snapshot(unit_of_work: UnitOfWork, context: TenantContext, request: RunRequest) -> None:
    """Raise for a snapshot the tenant does not have (`demand_snapshot_not_found`, `inventory_snapshot_not_found`), and
    `InvalidRunRequest` for settings that can never make a run of its data: accepted, the run would fail, or end empty.
    In its own short transactions, before the request's: a request never holds two of the pool's connections at
    once."""
    snapshot = await ingestion.get_snapshot(unit_of_work, context, request.snapshot_id)
    request.check_history(snapshot.grain.bucket, ((file.periods.first, file.periods.last) for file in snapshot.files))
    if request.inventory_snapshot_id is not None:
        await ingestion.get_inventory_snapshot(unit_of_work, context, request.inventory_snapshot_id)


async def request_run(
    connection: AsyncConnection,
    start: StartRun,
    context: TenantContext,
    request: RunRequest,
    run_id: UUID,
    *,
    actor: audit.Actor,
) -> UUID:
    """Start the run `run_id` for `request` and record who asked, in `connection`'s transaction. Call
    `check_snapshot` first."""
    details = {"scope": request.scope, "snapshot_id": str(request.snapshot_id), "as_of": request.as_of.isoformat()}
    if request.inventory_snapshot_id is not None:
        details["inventory_snapshot_id"] = str(request.inventory_snapshot_id)
    await audit.record(
        connection, context.tenant_id, actor, "forecast_run.requested", target=(RUN, run_id), details=details
    )
    return await start(context, request, run_id, actor.user_id)
