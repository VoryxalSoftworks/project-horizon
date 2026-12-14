"""The forecast review (issue #102): a tenant's runs, one run's manifest and accuracy, its series and one series'
chart. Light: PostgreSQL for the runs and ClickHouse for the series, never the lake nor the `ml` group, so the
API serves it."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import select

from horizon.core.clickhouse import Serving
from horizon.core.http.pagination import PageParams, decode_cursor, encode_cursor, paginate, query_digest
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.forecasting.domain import review
from horizon.modules.forecasting.domain.review import RunNotProjected, SeriesChart, SeriesKeys, SeriesNotFound
from horizon.modules.forecasting.domain.runs import RunAccuracy, RunNotFound, RunRecord, RunStatus
from horizon.modules.forecasting.infrastructure import accuracy_table, projections_table, runs_table, serving_reads
from horizon.modules.forecasting.infrastructure.runs_table import published_runs, runs
from horizon.modules.ingestion import api as ingestion

MAX_SEARCH = 64  # characters of a series search


@dataclass(frozen=True, slots=True)
class RunSummary:
    run: RunRecord
    published_at: datetime | None  # when the run became its scope's published run, while it still is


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
    query = select(runs, published_runs.c.published_at).outerjoin(
        published_runs, (published_runs.c.scope == runs.c.scope) & (published_runs.c.run_id == runs.c.id)
    )
    if scope is not None:
        query = query.where(runs.c.scope == scope)
    if status is not None:
        query = query.where(runs.c.status == status.value)
    key = query_digest("forecast-runs", scope or "", status.value if status else "")
    async with unit_of_work.transaction(context) as connection:
        rows, cursor = await paginate(
            connection, query, [runs.c.created_at, runs.c.id], page, query_id=key, descending=True
        )
    return [RunSummary(runs_table.record(row._mapping), row._mapping["published_at"]) for row in rows], cursor


async def get_review(unit_of_work: UnitOfWork, context: TenantContext, run_id: UUID) -> RunReview:
    async with unit_of_work.transaction(context) as connection:
        run = await runs_table.get_run(connection, run_id)
        if run is None:
            raise RunNotFound("no such forecast run")
        published = (
            await connection.execute(
                select(published_runs.c.published_at).where(
                    published_runs.c.scope == run.scope, published_runs.c.run_id == run_id
                )
            )
        ).scalar()
        accuracy = await accuracy_table.get_accuracy(connection, run_id)
        loaded = await projections_table.get_loaded(connection, run_id)
    return RunReview(RunSummary(run, published), accuracy, loaded is not None)


async def list_series(
    unit_of_work: UnitOfWork,
    serving: Serving,
    context: TenantContext,
    run_id: UUID,
    page: PageParams,
    search: str | None = None,
) -> tuple[list[SeriesKeys], str | None]:
    """One page of the run's series by id, those whose codes contain `search` (case ignored) when it is given."""
    await _projected(unit_of_work, context, run_id)
    key = query_digest("forecast-run-series", str(run_id), search or "")
    after = 0
    if page.cursor is not None:
        (value,) = decode_cursor(page.cursor, key, [int])
        after = int(str(value))
    found = await serving_reads.list_series(serving, context, run_id, after, page.limit + 1, search or None)
    if len(found) <= page.limit:
        return found, None
    found = found[: page.limit]
    return found, encode_cursor(key, [found[-1].series_id])


async def chart(
    unit_of_work: UnitOfWork, serving: Serving, context: TenantContext, run_id: UUID, series_id: int
) -> SeriesChart:
    """One series of the run: its recorded history before the as-of date, the forecast with its quantiles, and
    seasonal naive over the forecast's periods."""
    run = await _projected(unit_of_work, context, run_id)
    snapshot = await ingestion.get_snapshot(unit_of_work, context, run.snapshot_id)
    bucket = snapshot.grain.bucket
    keys, points = await serving_reads.series_forecast(serving, context, run_id, series_id)
    if keys is None:
        raise SeriesNotFound("the run has no such series")
    first = review.history_start(run.as_of, bucket, run.horizon)
    recorded = await serving_reads.series_history(serving, context, run.snapshot_id, series_id, first, run.as_of)
    shown = []
    day = first
    while day < run.as_of:
        shown.append((day, recorded.get(day)))
        day = review.step(day, 1, bucket)
    days = [point.period_start for point in points]
    benchmark = review.seasonal_naive([value for _, value in shown], len(days), review.SEASON_LENGTH[bucket])
    return SeriesChart(keys, tuple(shown), tuple(points), tuple(zip(days, benchmark, strict=True)))


async def _projected(unit_of_work: UnitOfWork, context: TenantContext, run_id: UUID) -> RunRecord:
    async with unit_of_work.transaction(context) as connection:
        run = await runs_table.get_run(connection, run_id)
        if run is None:
            raise RunNotFound("no such forecast run")
        if await projections_table.get_loaded(connection, run_id) is None:
            raise RunNotProjected("the run's series are not loaded into the serving store")
    return run
