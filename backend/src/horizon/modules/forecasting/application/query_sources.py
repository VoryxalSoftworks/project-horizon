"""Finds the data that a metric query is about (issue #135): a run with its demand history, and the newest stock
balances. Light: the API runs it, without the `ml` group."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from uuid import UUID

from horizon.core.clickhouse import Serving
from horizon.core.http.errors import raises
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.forecasting.application.inventory_health import newest_balances
from horizon.modules.forecasting.application.review import projected_run
from horizon.modules.forecasting.domain.inventory_health import NoInventoryBalances
from horizon.modules.forecasting.domain.review import RunNotProjected
from horizon.modules.forecasting.domain.runs import DEFAULT_SCOPE, RunNotFound
from horizon.modules.forecasting.infrastructure import health_reads, projections_table, runs_table
from horizon.modules.ingestion import api as ingestion


@dataclass(frozen=True, slots=True)
class QueriedRun:
    run_id: UUID
    snapshot_id: UUID
    keys: frozenset[str]  # of its series
    bucket: str


@dataclass(frozen=True, slots=True)
class QueriedBalances:
    snapshot_id: UUID
    day: date


class QuerySources:
    async def run(self, unit_of_work: UnitOfWork, context: TenantContext, run_id: UUID | None) -> QueriedRun:
        """The run, or the published one of the `default` scope. Raises RunNotFound, or RunNotProjected for a run whose
        series are not in the serving store, or not any more."""
        async with unit_of_work.transaction(context) as connection:
            if run_id is None:
                run_id = await runs_table.published_run_id(connection, DEFAULT_SCOPE)
                if run_id is None:
                    raise RunNotFound("no forecast run is published yet")
            pruned = await projections_table.is_pruned(connection, run_id)
        run = await projected_run(unit_of_work, context, run_id)
        if pruned:
            raise RunNotProjected("the run's series were deleted from the serving store")
        snapshot = await ingestion.get_snapshot(unit_of_work, context, run.snapshot_id)
        return QueriedRun(run.id, run.snapshot_id, snapshot.grain.keys, snapshot.grain.bucket)

    async def newest_balances(self, serving: Serving, context: TenantContext) -> QueriedBalances:
        """Raises NoInventoryBalances."""
        found = await newest_balances(serving, context)
        return QueriedBalances(found.snapshot_id, found.day)

    async def still_listed(self, serving: Serving, context: TenantContext, snapshot_id: UUID) -> bool:
        return await health_reads.balances(serving, context, snapshot_id) is not None

    async def snapshot_of(self, unit_of_work: UnitOfWork, context: TenantContext, run_id: UUID) -> UUID:
        """Raises RunNotFound."""
        async with unit_of_work.transaction(context) as connection:
            run = await runs_table.get_run(connection, run_id)
        if run is None:
            raise RunNotFound("no such forecast run")
        return run.snapshot_id


@raises(RunNotFound, RunNotProjected, NoInventoryBalances)
def query_sources() -> QuerySources:
    """`QuerySources` as a dependency of another module's route, with the errors it answers."""
    return QuerySources()
