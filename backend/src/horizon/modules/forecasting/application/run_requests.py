"""Asking for a forecast run through the API (#152), and asking it to stop (#636). Light: the API checks the snapshot,
then records the request and starts the workflow; the worker resolves the request into the run's manifest and registers
the run. To stop it, the API records the request and cancels the workflow, which alone marks the run."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit import api as audit
from horizon.modules.forecasting.application.run_places import start_in_place
from horizon.modules.forecasting.domain.run_places import RunCaps, RunPlace
from horizon.modules.forecasting.domain.runs import RUN, RunNotFound, RunNotRunning, RunRequest, RunStatus
from horizon.modules.forecasting.infrastructure import run_starts_table, runs_table
from horizon.modules.ingestion import api as ingestion

# The last argument is the user who asks, None for an API key.
StartRun = Callable[[TenantContext, RunRequest, RunPlace, str | None], Awaitable[UUID]]
CancelRun = Callable[[TenantContext, UUID], Awaitable[None]]


async def check_snapshot(
    unit_of_work: UnitOfWork, context: TenantContext, request: RunRequest
) -> ingestion.DemandSnapshot:
    """The request's snapshot. Raise for one the tenant does not have (`demand_snapshot_not_found`,
    `inventory_snapshot_not_found`), and `InvalidRunRequest` for settings that can never make a run of its data:
    accepted, the run would fail, or end empty. In its own short transactions, before the request's: a request never
    holds two of the pool's connections at once."""
    snapshot = await ingestion.get_snapshot(unit_of_work, context, request.snapshot_id)
    request.check_history(snapshot.grain.bucket, ((file.periods.first, file.periods.last) for file in snapshot.files))
    if request.inventory_snapshot_id is not None:
        await ingestion.get_inventory_snapshot(unit_of_work, context, request.inventory_snapshot_id)
    return snapshot


async def request_run(
    connection: AsyncConnection,
    start: StartRun,
    context: TenantContext,
    request: RunRequest,
    run_id: UUID,
    snapshot: ingestion.DemandSnapshot,
    caps: RunCaps,
    *,
    actor: audit.Actor,
) -> None:
    """Start the run `run_id` for `request` and record who asked, in `connection`'s transaction, or raise
    `RunLimitReached` or `TooManySeries`. `snapshot` is what `check_snapshot` found."""
    details = {"scope": request.scope, "snapshot_id": str(request.snapshot_id), "as_of": request.as_of.isoformat()}
    if request.inventory_snapshot_id is not None:
        details["inventory_snapshot_id"] = str(request.inventory_snapshot_id)

    async def recorded(place: RunPlace) -> None:
        await audit.record(
            connection, context.tenant_id, actor, "forecast_run.requested", target=(RUN, run_id), details=details
        )
        await start(context, request, place, actor.user_id)

    await start_in_place(connection, context, run_id, caps, recorded, snapshot=snapshot)


async def cancel_run(
    connection: AsyncConnection, cancel: CancelRun, context: TenantContext, run_id: UUID, *, actor: audit.Actor
) -> None:
    """Ask the run to stop and record who asked, in `connection`'s transaction. Raises `RunNotFound` for a run that the
    tenant does not have, and `RunNotRunning` for one that has ended. A run that no worker registered yet has only its
    start.

    The run can still complete before the request reaches it: then the request changes nothing, and it is published."""
    run = await runs_table.get_run(connection, run_id)
    if run is not None:
        status = run.seen_at(datetime.now(UTC)).status
        if status is not RunStatus.RUNNING:
            raise RunNotRunning(f"the run is {status.value}")
    else:
        ended = await run_starts_table.start_ended(connection, run_id)
        if ended is None:
            raise RunNotFound("no such forecast run")
        if ended:
            raise RunNotRunning("the run ended before it began")
    await audit.record(connection, context.tenant_id, actor, "forecast_run.cancel_requested", target=(RUN, run_id))
    await cancel(context, run_id)
