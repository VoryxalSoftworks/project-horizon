"""The caps of a tenant's forecast runs, held at every way to start one (issue #284, 13-hosting-substrates-and-sandbox
§5.3). Light: the API and the scheduler run it.

- `start_in_place` counts the tenant's runs that did not end, takes a place for one more and starts it, in one
  transaction. A run's place is free once its row in `forecasting.runs` says that it ended. `free_place` is for a run
  that failed before it had a row.
- `check_series` compares a snapshot's series with the cap, from numbers in PostgreSQL. It refuses a run asked for, and
  the worker asks again before it computes any run.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.errors import WorkflowsUnavailable
from horizon.core.settings import Limits
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.forecasting.domain.errors import RunLimitReached, TooManySeries
from horizon.modules.forecasting.domain.run_places import LOCK_WAIT, STARTS_KEPT, RunCaps, RunIsOver, RunPlace
from horizon.modules.forecasting.infrastructure import run_starts_table
from horizon.modules.ingestion import api as ingestion


def caps_of(limits: Limits) -> RunCaps:
    """The caps of the environment."""
    return RunCaps(limits.series_per_run, limits.run_concurrency)


async def check_series(connection: AsyncConnection, snapshot: ingestion.DemandSnapshot, max_series: int) -> bool:
    """Raise `TooManySeries` for a snapshot with more series than `max_series`. False when nobody counted them and its
    rows do not settle it: each series has a row at least."""
    series = await ingestion.series_count(connection, snapshot.id)
    if series is None:
        return snapshot.rows <= max_series
    if series > max_series:
        raise TooManySeries(f"the data has {series} series, and a forecast run has at most {max_series}")
    return True


async def start_in_place(
    connection: AsyncConnection,
    context: TenantContext,
    run_id: UUID,
    caps: RunCaps,
    start: Callable[[RunPlace], Awaitable[object]],
    *,
    snapshot: ingestion.DemandSnapshot | None = None,
) -> None:
    """Take a place for the run `run_id` and `start` its workflow, in `connection`'s transaction: the place goes with it
    when the start fails, and another start of the tenant waits until it ends. Raises `RunLimitReached`, and
    `TooManySeries` for a `snapshot` past the cap; without one, that is left to the worker.

    A run that was started before is refused by neither, and starting it again starts nothing. It keeps its place, or
    needs none: `start` raises `RunIsOver` for one whose workflow has ended."""
    if not await run_starts_table.lock_starts(connection, context.tenant_id, LOCK_WAIT):
        raise WorkflowsUnavailable("another forecast run is being started; try again")
    if not await run_starts_table.was_started(connection, run_id):
        if snapshot is not None:
            await check_series(connection, snapshot, caps.series_per_run)
        unfinished = await run_starts_table.unfinished_runs(connection)
        if unfinished >= caps.run_concurrency:
            raise RunLimitReached(f"{unfinished} forecast runs did not end yet; at most {caps.run_concurrency} at once")
        await run_starts_table.forget_starts(connection, STARTS_KEPT)
        await run_starts_table.add_start(connection, context.tenant_id, run_id)
    try:
        await start(RunPlace(run_id, caps.series_per_run))
    except RunIsOver:
        await run_starts_table.drop_start(connection, run_id)


async def free_place(unit_of_work: UnitOfWork, context: TenantContext, run_id: UUID) -> None:
    """The run ended before it was registered, so it has no row that says so."""
    async with unit_of_work.transaction(context) as connection:
        await run_starts_table.end_start(connection, context.tenant_id, run_id)
