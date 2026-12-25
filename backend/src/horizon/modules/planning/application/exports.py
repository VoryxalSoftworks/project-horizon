"""Whether a plan version can be exported now, and with which edits (issue #314): the API's side. The export itself is
the forecasting module's, as those of its runs; `export_rows` has the rows."""

from __future__ import annotations

from uuid import UUID

from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.planning.application.grid import StartLoad, ask_for_load
from horizon.modules.planning.domain.errors import AdjustmentsPending, PlanVersionNotFound
from horizon.modules.planning.infrastructure import adjustments_table, grid_loads_table, versions_table


async def plan_to_export(
    unit_of_work: UnitOfWork, context: TenantContext, version_id: UUID, *, start_load: StartLoad
) -> tuple[UUID, int]:
    """The run that the version is built on, and the `seq` of its last edit, all of them applied: what an export asked
    for now has. Raises PlanVersionNotFound, AdjustmentsPending, GridNotReady, after starting the load, or
    GridLoadFailed."""
    async with unit_of_work.transaction(context) as connection:
        version = await versions_table.get_version(connection, version_id)
        if version is None:
            raise PlanVersionNotFound("no such plan version")
        run = await grid_loads_table.get_run_periods(connection, version.run_id)
        since_failure = await grid_loads_table.since_failure(connection, version_id)
        progress = await adjustments_table.progress(connection, version_id)
    if run is None:
        await ask_for_load(context, version_id, since_failure, start_load)
    if progress.pending:
        raise AdjustmentsPending("edits of the version are still being applied", retry_after=3)
    return version.run_id, progress.seq
