"""The numbers of a published plan for a list of items (issue #145): what is copied for a supplier. They are those of
the grid and of the plan's export. Light: the API asks which plan it is, and the worker reads it."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from functools import partial
from uuid import UUID

from horizon.core.clickhouse import Serving
from horizon.core.clickhouse_loads import ProjectionMismatch
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.planning.application.export_rows import applied_edits
from horizon.modules.planning.application.exports import plan_to_export
from horizon.modules.planning.application.grid import StartLoad
from horizon.modules.planning.domain.errors import PlanVersionNotFound
from horizon.modules.planning.domain.grid import step
from horizon.modules.planning.infrastructure import grid_loads_table, versions_table
from horizon.modules.planning.infrastructure.edit_reads import Numbers
from horizon.modules.planning.infrastructure.export_reads import count_series, locations_with, read_items

ITEMS_AT_ONCE = 500  # of one query


@dataclass(frozen=True, slots=True)
class LastPublished:
    """The version of a scope that was published last, also once it is frozen, and its last edit, all applied."""

    version_id: UUID
    published_at: datetime
    edits_seq: int


@dataclass(frozen=True, slots=True)
class ItemDemand:
    item_code: str
    location_code: str | None  # None: the locations added up
    demand: tuple[float, ...]  # a number per period asked for


@dataclass(frozen=True, slots=True)
class ItemsOfPlan:
    """What a plan says of a list of items."""

    starts: list[date]  # the first day of each period, and of the one after the last
    locations: frozenset[str]  # of those asked for by name, the ones where the plan has one of the items
    rows: AsyncGenerator[ItemDemand]


async def last_published(
    unit_of_work: UnitOfWork, context: TenantContext, scope: str, *, start_load: StartLoad
) -> LastPublished | None:
    """None when no version of the scope is published. Raises what `plan_to_export` raises."""
    async with unit_of_work.transaction(context) as connection:
        version_id = await versions_table.last_published_id(connection, scope)
        version = None if version_id is None else await versions_table.get_version(connection, version_id)
    if version is None or version.published_at is None:
        return None
    _, seq = await plan_to_export(unit_of_work, context, version.id, start_load=start_load)
    return LastPublished(version.id, version.published_at, seq)


async def read_plan_items(
    unit_of_work: UnitOfWork,
    serving: Serving,
    context: TenantContext,
    version_id: UUID,
    edits_seq: int,
    items: Sequence[str],
    *,
    locations: Sequence[str] | None,
    by_location: bool,
    periods: int,
) -> ItemsOfPlan:
    """The first day of each of the plan's first `periods` (fewer when the plan has fewer) and of the one after them,
    and the demand of the items by code, over all customers, channels and demand types, and over `locations` (None:
    all), each by itself or added up. An item that the plan does not have there is not among them. Raises
    PlanVersionNotFound, or ProjectionMismatch where ClickHouse does not hold every series of the run."""
    async with unit_of_work.transaction(context) as connection:
        version = await versions_table.get_version(connection, version_id)
        if version is None:
            raise PlanVersionNotFound("no such plan version")
        run = await grid_loads_table.get_run_periods(connection, version.run_id)
        series = await grid_loads_table.loaded_series(connection, version.run_id)
    if run is None or series is None:
        raise ProjectionMismatch(f"run {version.run_id}: read before it was loaded")
    ask = partial(serving.query, context)
    if (held := await count_series(ask, version.run_id, run.forecast_table)) != series:
        raise ProjectionMismatch(f"run {version.run_id}: ClickHouse holds {held} of its {series} series")
    applied = await applied_edits(unit_of_work, ask, context, version_id, edits_seq)
    numbers = Numbers(version_id, version.run_id, {}, run.periods, applied, run.forecast_table)
    shown = min(periods, run.periods)

    async def rows() -> AsyncGenerator[ItemDemand]:
        ordered = sorted(items)
        for start in range(0, len(ordered), ITEMS_AT_ONCE):
            asked = ordered[start : start + ITEMS_AT_ONCE]
            for row in await read_items(ask, numbers, asked, locations, by_location=by_location, periods=shown):
                yield ItemDemand(*row)

    there = (
        await locations_with(ask, version.run_id, run.forecast_table, items, locations) if locations else frozenset()
    )
    return ItemsOfPlan([step(run.first, place, run.bucket) for place in range(shown + 1)], there, rows())
