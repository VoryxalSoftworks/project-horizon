"""The demand of a published plan by item-location (issue #46): what purchases are worked out from. The numbers are
those of the grid and of the plan's export. Light: the API asks which plan it is, and the worker reads it."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from dataclasses import dataclass
from datetime import date
from functools import partial
from uuid import UUID

import pyarrow as pa

from horizon.core.clickhouse import Serving
from horizon.core.clickhouse_loads import ProjectionMismatch
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.planning.application.export_rows import applied_edits
from horizon.modules.planning.application.exports import plan_to_export
from horizon.modules.planning.application.grid import StartLoad
from horizon.modules.planning.domain.errors import PlanVersionNotFound, PlanVersionWrongState
from horizon.modules.planning.domain.grid import step
from horizon.modules.planning.domain.versions import PlanStatus
from horizon.modules.planning.infrastructure import grid_loads_table, versions_table
from horizon.modules.planning.infrastructure.edit_reads import Numbers, cut_run
from horizon.modules.planning.infrastructure.export_reads import read_item_locations

BLOCK_CELLS = 5_000_000  # series times periods of one block, as an edit's
BLOCK_SERIES = 200_000  # and series: a block has under three times as many, and the reader answers 1,000,000 rows


@dataclass(frozen=True, slots=True)
class PlanItems:
    """The item-locations of some items, all that the plan has of them."""

    first: str  # the first item, and the last one
    last: str
    rows: pa.Table  # item_code, location_code, demand_type, and `demand`, a number per period


async def published_plan(
    unit_of_work: UnitOfWork, context: TenantContext, version_id: UUID, *, start_load: StartLoad
) -> tuple[UUID, int]:
    """The run and the last edit of a plan that is published, or was until it froze. Raises PlanVersionNotFound,
    PlanVersionWrongState, and what `plan_to_export` raises."""
    async with unit_of_work.transaction(context) as connection:
        version = await versions_table.get_version(connection, version_id)
    if version is None:
        raise PlanVersionNotFound("no such plan version")
    if version.status not in (PlanStatus.PUBLISHED, PlanStatus.FROZEN):
        raise PlanVersionWrongState(f"the version is {version.status.value}: purchases need a published or frozen one")
    return await plan_to_export(unit_of_work, context, version_id, start_load=start_load)


async def plan_to_buy_from(unit_of_work: UnitOfWork, context: TenantContext, like: UUID | None) -> UUID | None:
    """The version published last, frozen or not, of the scope of `like`; of any scope without `like`, or once that
    version is deleted. None before the first publication."""
    async with unit_of_work.transaction(context) as connection:
        known = None if like is None else await versions_table.get_version(connection, like)
        return await versions_table.last_published_id(connection, None if known is None else known.scope)


async def read_plan_demand(
    unit_of_work: UnitOfWork, serving: Serving, context: TenantContext, version_id: UUID, edits_seq: int
) -> tuple[list[date], AsyncGenerator[PlanItems]]:
    """The first day of each period and of the one after the last, and the plan's demand in blocks of items, by code.
    The blocks end in a ProjectionMismatch where ClickHouse does not hold every series of the run."""
    async with unit_of_work.transaction(context) as connection:
        version = await versions_table.get_version(connection, version_id)
        if version is None:
            raise PlanVersionNotFound("no such plan version")
        run = await grid_loads_table.get_run_periods(connection, version.run_id)
        series = await grid_loads_table.loaded_series(connection, version.run_id)
    if run is None or series is None:
        raise ProjectionMismatch(f"run {version.run_id}: read before it was loaded")
    ask = partial(serving.query, context)
    applied = await applied_edits(unit_of_work, ask, context, version_id, edits_seq)
    numbers = Numbers(version_id, version.run_id, {}, run.periods, applied, run.forecast_table)

    async def blocks() -> AsyncGenerator[PlanItems]:
        read = 0
        most = max(1, min(BLOCK_CELLS // run.periods, BLOCK_SERIES))
        slices = await cut_run(ask, numbers.run_id, numbers.forecast_table, most, "", {})
        for first, last in dict.fromkeys((one.first, one.last) for one in slices):  # an item is never cut here
            rows = await read_item_locations(serving, context, numbers, first, last)
            read += sum(int(str(one)) for one in rows.column("series").to_pylist())
            yield PlanItems(first, last, rows)
        if read != series:
            raise ProjectionMismatch(f"run {version.run_id}: ClickHouse holds {read} of its {series} series")

    return [step(run.first, place, run.bucket) for place in range(run.periods + 1)], blocks()
