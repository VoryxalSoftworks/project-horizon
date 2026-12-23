"""Pin the forecast run a plan is built on, so that retention never deletes its projections (issue #29,
02-data-platform §4.4). Light: the API runs it, without the `ml` group."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.errors import raises
from horizon.core.tenancy import TenantContext
from horizon.modules.forecasting.domain.errors import RunNotPublished
from horizon.modules.forecasting.domain.runs import RunNotFound
from horizon.modules.forecasting.infrastructure import pins_table, runs_table


async def pin_published_run_in(connection: AsyncConnection, context: TenantContext, run_id: UUID) -> str:
    """Pin the run for good, in the caller's transaction, and return its scope. Only the scope's published run can be
    pinned: retention may already be deleting any other. Raises RunNotFound or RunNotPublished."""
    await pins_table.lock_pins(connection)  # retention reads which runs it may delete before this, or after the pin
    run = await runs_table.get_run(connection, run_id)
    if run is None:
        raise RunNotFound("no such forecast run")
    if await runs_table.published_run_id(connection, run.scope) != run_id:
        raise RunNotPublished("the run is not its scope's published run")
    await pins_table.insert_pin(connection, context.tenant_id, run_id)
    return run.scope


@raises(RunNotFound, RunNotPublished)
def run_pinner() -> Callable[[AsyncConnection, TenantContext, UUID], Awaitable[str]]:
    """`pin_published_run_in` as a dependency of another module's route, with the errors it answers."""
    return pin_published_run_in
