"""The planning grid (issue #414, 05-planning-engine §2, 09-api-design §4): a plan version's numbers at any level of its
hierarchies: the point forecast of the run it is built on, and the same with the plan's edits (#431).

ClickHouse sums, PostgreSQL knows what the plan version is made of, what is loaded and the names. A plan version whose
run or hierarchy versions are not loaded yet has its load started, and the caller asks again."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import NoReturn
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.clickhouse import Serving
from horizon.core.http.pagination import PageParams, decode_cursor, encode_cursor, query_digest
from horizon.core.ranges import DECIMALS, group_range
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.catalog.api import (
    read_hierarchy_level_counts_in,
    read_member_names_in,
    read_node_names_in,
)
from horizon.modules.planning.application.overlaps import locks_around
from horizon.modules.planning.domain.demand_types import DemandType, demand_type_of
from horizon.modules.planning.domain.edits import Change, Operation, Progress, Span
from horizon.modules.planning.domain.errors import GridLoadFailed, GridNotReady, PlanVersionNotFound
from horizon.modules.planning.domain.grid import (
    OUTSIDE,
    GridPage,
    GridQuery,
    GridRow,
    Hierarchy,
    Level,
    LockPage,
    LockRow,
    NoRanges,
    RangePage,
    RangeRow,
    columns,
    has_ranges,
    step,
)
from horizon.modules.planning.domain.versions import PlanStatus
from horizon.modules.planning.infrastructure import adjustments_table, grid_loads_table, grid_reads, versions_table

ASK_AGAIN_SECONDS = 3
LEVELS = (0.1, 0.9)  # of the ranges: the 80 % one
FAILED_FOR = timedelta(minutes=15)  # a load that failed for good is not started again before

StartLoad = Callable[[TenantContext, UUID], Awaitable[None]]
# How many periods ahead the backtest of a run went. The forecasting module has it, and the API's image cannot import
# its `api.py`, so the entrypoint passes it in, as it does `PinRun`.
TestedPeriods = Callable[[AsyncConnection, UUID], Awaitable[int]]


@dataclass(frozen=True, slots=True)
class Loaded:
    """What a plan version is made of, once all of it is loaded."""

    run_id: UUID
    status: PlanStatus
    progress: Progress  # of its edits
    versions: dict[Hierarchy, UUID]
    run: grid_loads_table.RunPeriods
    tested: int  # periods ahead; 0 when nobody asked
    since_failure: timedelta | None  # how long ago a load of it last failed for good

    @property
    def source(self) -> grid_reads.Run:
        return grid_reads.Run(self.run_id, self.run.forecast_table, self.run.by_code)


@dataclass(frozen=True, slots=True)
class Ready:
    """The same, for a query of the grid."""

    run_id: UUID
    status: PlanStatus
    progress: Progress  # of its edits
    versions: dict[Hierarchy, UUID]
    run: grid_loads_table.RunPeriods
    tested: int  # periods ahead; 0 when nobody asked
    demand_type: DemandType | None  # of every number of the answer
    query: GridQuery  # what to read: it names the type when the run has several
    since_failure: timedelta | None  # how long ago a load of it last failed for good

    @property
    def source(self) -> grid_reads.Run:
        return grid_reads.Run(self.run_id, self.run.forecast_table, self.run.by_code)


async def query_grid(
    unit_of_work: UnitOfWork,
    serving: Serving,
    context: TenantContext,
    version_id: UUID,
    query: GridQuery,
    page: PageParams,
    *,
    start_load: StartLoad,
) -> GridPage:
    """One page of rows, by code. Raises PlanVersionNotFound, InvalidGridQuery, DemandTypeRequired,
    InvalidCursor, GridNotReady or GridLoadFailed."""
    plan = await ready(unit_of_work, context, version_id, query, start_load)
    shown = columns(query, plan.run.first, plan.run.periods, plan.run.bucket)
    digest, after = _place(version_id, query, page)
    asked = (serving, context, plan.query, plan.source, plan.versions, after, page.limit + 1, shown)
    found, added = await asyncio.gather(
        grid_reads.read_rows(*asked),
        grid_reads.read_added(*asked, grid_reads.Applied(version_id, plan.progress)),
    )
    more, found = len(found) > page.limit, found[: page.limit]
    async with unit_of_work.transaction(context) as connection:
        codes = [row.code for row in found if row.code != OUTSIDE]
        names = await _names(connection, query.shown, plan.versions, codes)
    rows = tuple(
        GridRow(
            row.code,
            names.get(row.code),
            row.series,
            tuple(shown.of(row.values)),
            tuple(shown.of(_edited(row.values, added.get(row.code)))),
        )
        for row in found
    )
    cursor = encode_cursor(digest, [found[-1].code]) if more else None
    return GridPage(plan.demand_type, shown.starts, rows, cursor, plan.progress.seq, plan.progress.pending)


def _edited(values: list[float], added: list[float] | None) -> list[float]:
    return values if added is None else [round(one + more, DECIMALS) for one, more in zip(values, added, strict=True)]


async def query_ranges(
    unit_of_work: UnitOfWork,
    serving: Serving,
    context: TenantContext,
    version_id: UUID,
    query: GridQuery,
    page: PageParams,
    *,
    start_load: StartLoad,
    tested_periods: TestedPeriods,
) -> RangePage:
    """The ranges of the rows that `query_grid` answers to the same arguments (`horizon.core.ranges`): the numbers come
    first, and these after them. Raises what `query_grid` raises."""
    plan = await ready(unit_of_work, context, version_id, query, start_load, tested_periods)
    shown = columns(query, plan.run.first, plan.run.periods, plan.run.bucket)
    digest, after = _place(version_id, query, page)
    if not has_ranges(query, plan.run.bucket):
        return RangePage(plan.demand_type, NoRanges.WEEKS_ONLY)
    asked = (serving, context, plan.query, plan.source, plan.versions, after, page.limit + 1)
    found, missed = await asyncio.gather(grid_reads.read_rows(*asked, shown), grid_reads.read_errors(*asked))
    if found and not missed:
        return RangePage(plan.demand_type, NoRanges.RUN_WITHOUT_ERRORS)
    more, found = len(found) > page.limit, found[: page.limit]
    errors = {one.code: one for one in missed}
    alone = [errors[row.code].one_series for row in found if row.series == 1 and row.code in errors]
    own = (
        await grid_reads.read_own_ranges(serving, context, plan.run_id, plan.versions, alone, shown, LEVELS)
        if alone
        else {}
    )
    rows = tuple(_range(row, errors.get(row.code), own) for row in found)
    cursor = encode_cursor(digest, [found[-1].code]) if more else None
    measured = min(max(plan.tested - shown.skipped, 0), shown.length)
    return RangePage(plan.demand_type, None, shown.starts, measured, rows, cursor)


async def query_locks(
    unit_of_work: UnitOfWork,
    serving: Serving,
    context: TenantContext,
    version_id: UUID,
    query: GridQuery,
    page: PageParams,
    *,
    start_load: StartLoad,
) -> LockPage:
    """How many series of the rows that `query_grid` answers to the same arguments are locked: those rows only that have
    one. Raises what `query_grid` raises."""
    plan = await ready(unit_of_work, context, version_id, query, start_load)
    shown = columns(query, plan.run.first, plan.run.periods, plan.run.bucket)
    _, after = _place(version_id, query, page)
    if not shown.length:
        return LockPage(plan.demand_type, shown.starts, (), plan.progress.seq)
    places = Span(shown.skipped, shown.length)
    first, last = (
        step(plan.run.first, place, plan.run.bucket) for place in (shown.skipped, shown.skipped + shown.length - 1)
    )
    # What a lock has to meet to show here: only its scope and periods are looked at.
    asked = Change(Operation.LOCK, 0.0, plan.query.conditions, first, last, plan.query.demand_type)
    async with unit_of_work.transaction(context) as connection:
        held = await locks_around(
            connection, version_id, plan.versions, asked, plan.run, places, up_to=plan.progress.seq
        )
    if held is None:
        return LockPage(plan.demand_type, shown.starts, (), plan.progress.seq)
    found = await grid_reads.read_locked(
        serving, context, plan.query, plan.source, plan.versions, after, page.limit, shown, held
    )
    rows = tuple(LockRow(row.code, row.whole, row.partly) for row in found)
    return LockPage(plan.demand_type, shown.starts, rows, plan.progress.seq)


def _range(
    row: grid_reads.Summed, errors: grid_reads.Missed | None, own: dict[str, list[grid_reads.Bounds]]
) -> RangeRow:
    """A row of one series has the series' own calibrated range, as everywhere else."""
    if errors is None:
        return RangeRow(row.code, row.series, 0, None, None)
    if row.series == 1:
        bounds = own.get(errors.one_series)
    else:
        found = group_range([round(value, DECIMALS) for value in row.values], errors.sums, LEVELS)
        bounds = None if found is None else [(one[0], one[1]) for one in found]
    if bounds is None or len(bounds) != len(row.values):
        return RangeRow(row.code, row.series, errors.measured, None, None)
    low, high = tuple(one[0] for one in bounds), tuple(one[1] for one in bounds)
    return RangeRow(row.code, row.series, errors.measured, low, high)


async def ready(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    version_id: UUID,
    query: GridQuery,
    start_load: StartLoad,
    tested_periods: TestedPeriods | None = None,
) -> Ready:
    """The plan version, if it has the levels asked for and all of it is loaded. Raises PlanVersionNotFound,
    InvalidGridQuery, DemandTypeRequired, GridNotReady, after starting the load, or GridLoadFailed."""
    made = await loaded(unit_of_work, context, version_id, query.check_levels, start_load, tested_periods)
    types = made.run.demand_types
    demand_type = demand_type_of(types, query.demand_type)
    query = replace(query, demand_type=demand_type if len(types) > 1 else None)
    return Ready(
        made.run_id,
        made.status,
        made.progress,
        made.versions,
        made.run,
        made.tested,
        demand_type,
        query,
        made.since_failure,
    )


async def loaded(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    version_id: UUID,
    check: Callable[[Mapping[Hierarchy, int]], None],
    start_load: StartLoad,
    tested_periods: TestedPeriods | None = None,
) -> Loaded:
    """The plan version, if all of it is loaded. `check` gets how many levels each of its hierarchies has, and refuses
    what they lack before anything is loaded. Raises PlanVersionNotFound, GridNotReady, after starting the load, or
    GridLoadFailed."""
    async with unit_of_work.transaction(context) as connection:
        version = await versions_table.get_version(connection, version_id)
        if version is None:
            raise PlanVersionNotFound("no such plan version")
        made_with = await versions_table.hierarchy_version_ids(connection, version_id)
        versions = {Hierarchy(name): id_ for name, id_ in made_with.items()}
        counts = await read_hierarchy_level_counts_in(connection, versions.values())
        run = await grid_loads_table.get_run_periods(connection, version.run_id)
        hierarchies = await grid_loads_table.loaded_hierarchies(connection, versions.values())
        since_failure = await grid_loads_table.since_failure(connection, version_id)
        progress = await adjustments_table.progress(connection, version_id)
        tested = 0 if tested_periods is None else await tested_periods(connection, version.run_id)
    check({name: counts[id_] for name, id_ in versions.items()})
    if run is None or hierarchies != set(versions.values()):
        await ask_for_load(context, version_id, since_failure, start_load)
    return Loaded(version.run_id, version.status, progress, versions, run, tested, since_failure)


async def ask_for_load(
    context: TenantContext, version_id: UUID, since_failure: timedelta | None, start_load: StartLoad
) -> NoReturn:
    """Start the load of a plan version that is not loaded, unless it just failed. Raises GridNotReady or
    GridLoadFailed."""
    if since_failure is not None and since_failure < FAILED_FOR:
        seconds = int((FAILED_FOR - since_failure).total_seconds())
        raise GridLoadFailed("the plan version could not be loaded for the grid", retry_after=seconds)
    await start_load(context, version_id)
    raise GridNotReady("the plan version is being loaded for the grid", retry_after=ASK_AGAIN_SECONDS)


def _place(version_id: UUID, query: GridQuery, page: PageParams) -> tuple[str, str | None]:
    """The digest that the cursors of the query carry, and the code the page comes after. The numbers and the ranges
    share both, so a cursor of either is good for the other."""
    digest = query_digest("planning.grid", str(version_id), repr(query))
    return digest, None if page.cursor is None else str(decode_cursor(page.cursor, digest, [str])[0])


async def _names(
    connection: AsyncConnection, shown: Level, versions: dict[Hierarchy, UUID], codes: list[str]
) -> dict[str, str]:
    if shown.level == 1:
        return await read_member_names_in(connection, shown.hierarchy.value, codes)
    return await read_node_names_in(connection, versions[shown.hierarchy], codes)
