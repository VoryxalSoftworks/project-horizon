"""Whether a run can be read, for the routes of other modules. Light: the API runs it, without the `ml` group."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from uuid import UUID

from horizon.core.http.errors import raises
from horizon.core.http.resources import Database
from horizon.core.tenancy import TenantContext
from horizon.modules.forecasting.domain.runs import RunNotCompleted, RunNotFound, RunStatus
from horizon.modules.forecasting.infrastructure import runs_table


@raises(RunNotFound, RunNotCompleted)
def completed_run(database: Database) -> Callable[[TenantContext, UUID], Awaitable[None]]:
    """A dependency that refuses a run that is not completed, with the errors it answers."""

    async def check(context: TenantContext, run_id: UUID) -> None:
        async with database.transaction(context) as connection:
            run = await runs_table.get_run(connection, run_id)
        if run is None:
            raise RunNotFound("no such forecast run")
        if run.status is not RunStatus.COMPLETED:
            raise RunNotCompleted("the run is not completed")

    return check
