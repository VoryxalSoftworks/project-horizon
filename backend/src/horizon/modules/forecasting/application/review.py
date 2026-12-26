"""The forecast review (issue #102): a tenant's runs, one run's manifest and accuracy, its series and one series'
chart. Light: PostgreSQL for the runs and ClickHouse for the series, never the lake nor the `ml` group, so the
API serves it."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import func, select

from horizon.core.clickhouse import Serving
from horizon.core.http.errors import InvalidCursor
from horizon.core.http.pagination import PageParams, decode_cursor, encode_cursor, paginate, query_digest
from horizon.core.ranges import DECIMALS, group_range
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.forecasting.domain import review
from horizon.modules.forecasting.domain.ranges import (
    GroupKey,
    GroupPeriod,
    GroupRange,
    RunWithoutRanges,
    UnknownGrouping,
)
from horizon.modules.forecasting.domain.review import RunNotProjected, SeriesChart, SeriesKeys, SeriesNotFound
from horizon.modules.forecasting.domain.run_policies import RunPolicy, RunWithoutPolicies
from horizon.modules.forecasting.domain.runs import RunAccuracy, RunNotFound, RunRecord, RunStatus
from horizon.modules.forecasting.infrastructure import accuracy_table, projections_table, runs_table, serving_reads
from horizon.modules.forecasting.infrastructure.runs_table import published_runs, runs
from horizon.modules.ingestion import api as ingestion

MAX_SEARCH = 64  # characters of a series search

# The run's own time, or its pointer's for a run published before `runs.published_at` existed and still current.
_on_pointer = (published_runs.c.scope == runs.c.scope) & (published_runs.c.run_id == runs.c.id)
_published_at = func.coalesce(runs.c.published_at, published_runs.c.published_at).label("first_published_at")


@dataclass(frozen=True, slots=True)
class RunSummary:
    run: RunRecord
    published_at: datetime | None  # when the run first became its scope's published run; kept when superseded


@dataclass(frozen=True, slots=True)
class RunReview:
    summary: RunSummary
    accuracy: RunAccuracy | None  # None for a run that is not completed, or completed before #102
    projected: bool  # its series can be read (`series`, `chart`)


async def list_runs(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    page: PageParams,
    *,
    scope: str | None = None,
    status: RunStatus | None = None,
) -> tuple[list[RunSummary], str | None]:
    """One page of the tenant's runs, newest first."""
    query = select(runs, _published_at).outerjoin(published_runs, _on_pointer)
    if scope is not None:
        query = query.where(runs.c.scope == scope)
    if status is not None:
        query = query.where(runs_table.current_status == status.value)
    key = query_digest("forecast-runs", scope or "", status.value if status else "")
    async with unit_of_work.transaction(context) as connection:
        rows, cursor = await paginate(
            connection, query, [runs.c.created_at, runs.c.id], page, query_id=key, descending=True
        )
    now = datetime.now(UTC)
    return [
        RunSummary(runs_table.record(row._mapping).seen_at(now), row._mapping["first_published_at"]) for row in rows
    ], cursor


async def get_review(unit_of_work: UnitOfWork, context: TenantContext, run_id: UUID) -> RunReview:
    async with unit_of_work.transaction(context) as connection:
        run = await runs_table.get_run(connection, run_id)
        if run is None:
            raise RunNotFound("no such forecast run")
        published = (
            await connection.execute(
                select(_published_at).outerjoin(published_runs, _on_pointer).where(runs.c.id == run_id)
            )
        ).scalar()
        accuracy = await accuracy_table.get_accuracy(connection, run_id)
        loaded = await projections_table.get_loaded(connection, run_id)
    return RunReview(RunSummary(run.seen_at(datetime.now(UTC)), published), accuracy, loaded is not None)


async def list_series(
    unit_of_work: UnitOfWork,
    serving: Serving,
    context: TenantContext,
    run_id: UUID,
    page: PageParams,
    search: str | None = None,
) -> tuple[list[SeriesKeys], str | None]:
    """One page of the run's series by id, those whose codes contain `search` (case ignored) when it is given."""
    await projected_run(unit_of_work, context, run_id)
    key = query_digest("forecast-run-series", str(run_id), search or "")
    start = 0  # the first series id to list; 0 is a valid id
    if page.cursor is not None:
        (value,) = decode_cursor(page.cursor, key, [int])
        after = int(str(value))
        if not 0 <= after < 2**64:  # a series id is a UInt64
            raise InvalidCursor("the cursor is not valid for this list")
        if after == 2**64 - 1:
            return [], None  # the largest id was the last
        start = after + 1
    found = await serving_reads.list_series(serving, context, run_id, start, page.limit + 1, search or None)
    if len(found) <= page.limit:
        return found, None
    found = found[: page.limit]
    return found, encode_cursor(key, [found[-1].series_id])


async def chart(
    unit_of_work: UnitOfWork, serving: Serving, context: TenantContext, run_id: UUID, series_id: int
) -> SeriesChart:
    """One series of the run: its recorded history before the first forecast period, the forecast with its
    quantiles, and seasonal naive over the forecast's periods. The periods come from the forecast, which starts at
    a period boundary, not from the as-of date, which need not be one."""
    run = await projected_run(unit_of_work, context, run_id)
    snapshot = await ingestion.get_snapshot(unit_of_work, context, run.snapshot_id)
    bucket = snapshot.grain.bucket
    keys, points = await serving_reads.series_forecast(serving, context, run_id, series_id)
    if keys is None:
        raise SeriesNotFound("the run has no such series")
    start = points[0].period_start
    first = review.history_start(start, bucket, run.horizon)
    recorded = await serving_reads.series_history(serving, context, run.snapshot_id, series_id, first, start)
    shown = []
    day = first
    while day < start:
        shown.append((day, recorded.get(day)))
        day = review.step(day, 1, bucket)
    days = [point.period_start for point in points]
    benchmark = review.seasonal_naive([value for _, value in shown], len(days), review.SEASON_LENGTH[bucket])
    return SeriesChart(keys, tuple(shown), tuple(points), tuple(zip(days, benchmark, strict=True)))


async def list_ranges(
    unit_of_work: UnitOfWork, serving: Serving, context: TenantContext, run_id: UUID, by: GroupKey, page: PageParams
) -> tuple[list[GroupRange], str | None]:
    """One page of the groups of the run's series that share a key, by code: the sum of their forecasts and its range
    (`horizon.core.ranges`). A group of one series has that series' own range. Raises `UnknownGrouping` for a key the
    series do not have, and `RunWithoutRanges` for a run that stored no errors."""
    run = await projected_run(unit_of_work, context, run_id)
    if by.column is not None:
        snapshot = await ingestion.get_snapshot(unit_of_work, context, run.snapshot_id)
        if by.column not in snapshot.grain.keys:
            raise UnknownGrouping(f"the run's series have no {by.value}")
    key = query_digest("forecast-run-ranges", str(run_id), by.value)
    after = None
    if page.cursor is not None:
        code, demand_type = decode_cursor(page.cursor, key, [str, str])
        after = str(code), str(demand_type)
    found = await serving_reads.group_errors(serving, context, run_id, by, after, page.limit + 1)
    if not found:
        if after is None:
            raise RunWithoutRanges("the run was made without the errors that ranges of groups need")
        return [], None
    more, found = len(found) > page.limit, found[: page.limit]
    ends = [(group.code, group.demand_type) for group in (found[0], found[-1])]
    forecasts = await serving_reads.group_forecasts(serving, context, run_id, by, ends[0], ends[1])
    groups = [_group(group, forecasts.get((group.code, group.demand_type), [])) for group in found]
    return groups, encode_cursor(key, list(ends[1])) if more else None


def _group(group: serving_reads.GroupErrors, periods: list[serving_reads.GroupForecast]) -> GroupRange:
    points = [round(period.forecast, DECIMALS) for period in periods]
    levels = periods[0].levels if periods else []
    if group.series == 1:
        spread = [tuple(period.quantiles) for period in periods]
    else:
        spread = group_range(points, group.errors, levels) or [() for _ in periods]
    return GroupRange(
        group.code,
        group.demand_type,
        group.series,
        tuple(
            GroupPeriod(period.period_start, point, tuple(sorted(zip(levels, values, strict=False))))
            for period, point, values in zip(periods, points, spread, strict=True)
        ),
    )


async def list_policies(
    unit_of_work: UnitOfWork,
    serving: Serving,
    context: TenantContext,
    run_id: UUID,
    page: PageParams,
    item_code: str | None = None,
) -> tuple[list[RunPolicy], str | None]:
    """One page of the run's inventory policies by item and location, those of `item_code` when it is given. Raises
    `RunWithoutPolicies` for a run that has none; an item it does not have gives an empty page."""
    await projected_run(unit_of_work, context, run_id)
    key = query_digest("forecast-run-inventory-policies", str(run_id), item_code or "")
    after = None
    if page.cursor is not None:
        item, location, demand_type = decode_cursor(page.cursor, key, [str, str, str])
        after = str(item), str(location), str(demand_type)
    found = await serving_reads.list_policies(serving, context, run_id, item_code, after, page.limit + 1)
    if not found and not await serving_reads.has_policies(serving, context, run_id):
        raise RunWithoutPolicies(
            "the run has no inventory policies: it was made or loaded before runs had them, or they were pruned"
        )
    if len(found) <= page.limit:
        return found, None
    found = found[: page.limit]
    last = found[-1]
    return found, encode_cursor(key, [last.item_code, last.location_code or "", last.demand_type or ""])


async def projected_run(unit_of_work: UnitOfWork, context: TenantContext, run_id: UUID) -> RunRecord:
    """The run, when its projections are loaded."""
    async with unit_of_work.transaction(context) as connection:
        run = await runs_table.get_run(connection, run_id)
        if run is None:
            raise RunNotFound("no such forecast run")
        if await projections_table.get_loaded(connection, run_id) is None:
            raise RunNotProjected("the run's series are not loaded into the serving store")
    return run
