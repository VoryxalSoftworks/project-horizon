"""Answers a metric query (issue #135): looks up its names, checks the permission of each metric, finds the data it is
about and reads it as the caller's tenant. The route and the copilot's tools both come through here.

The planning module reads a plan's numbers (issue #563), so that a plan has one number here and in its grid. It also
reads the forecast of a run that a plan is built on, which it has in one row per series."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Set
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date
from typing import Protocol
from uuid import UUID

from horizon.core.clickhouse import Serving
from horizon.core.http.errors import Forbidden, ServingBusy
from horizon.core.permissions import Permission
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.copilot.domain.errors import InvalidMetricQuery
from horizon.modules.copilot.domain.model import (
    DEMAND_TYPE,
    LEVELS,
    MEMBERS,
    PERIOD,
    Bucket,
    Chosen,
    Dimension,
    MetricQuery,
    SemanticModels,
    Source,
    check_series,
    choose,
)
from horizon.modules.copilot.infrastructure import metric_reads
from horizon.modules.planning import api as planning


class QueriedRun(Protocol):
    """A run whose series are in the serving store."""

    @property
    def run_id(self) -> UUID: ...
    @property
    def snapshot_id(self) -> UUID: ...
    @property
    def keys(self) -> Set[str]: ...
    @property
    def bucket(self) -> str: ...


class QueriedBalances(Protocol):
    @property
    def snapshot_id(self) -> UUID: ...
    @property
    def day(self) -> date: ...


class QuerySources(Protocol):
    """What finds the data of a query. The forecasting module has it, and its `api.py` needs the `ml` group, which the
    API's image does not have, so the entrypoint passes it in."""

    async def run(self, unit_of_work: UnitOfWork, context: TenantContext, run_id: UUID | None) -> QueriedRun:
        """The run, or the published one of the `default` scope."""

    async def newest_balances(self, serving: Serving, context: TenantContext) -> QueriedBalances: ...

    async def still_listed(self, serving: Serving, context: TenantContext, snapshot_id: UUID) -> bool:
        """Whether the balances are all there, asked after reading them."""

    async def snapshot_of(self, unit_of_work: UnitOfWork, context: TenantContext, run_id: UUID) -> UUID:
        """The demand history that a run was made from."""


class PlanSource(Protocol):
    """What reads a plan's numbers: `planning.PlanMetrics`."""

    async def plan(
        self,
        unit_of_work: UnitOfWork,
        serving: Serving,
        context: TenantContext,
        version_id: UUID | None,
        question: planning.Question,
    ) -> planning.PlanAnswer:
        """Of the version, or of the one of the `default` scope that was published last."""

    async def run(
        self,
        unit_of_work: UnitOfWork,
        serving: Serving,
        context: TenantContext,
        run_id: UUID,
        question: planning.Question,
    ) -> tuple[planning.AnswerRow, ...] | None:
        """The forecast of a run; None when no plan is built on it."""


@dataclass(frozen=True, slots=True)
class AnswerRow:
    dimensions: Mapping[str, str | None]  # None: the series under no node of the level's hierarchy
    values: Mapping[str, float | None]  # None: no row of the data has the number


@dataclass(frozen=True, slots=True)
class PlanRead:
    """The plan version that an answer is of, and how many of its edits are in it."""

    version_id: UUID
    edits_seq: int  # the edits up to it are in
    edits_pending: bool  # whether there are later ones, still to be applied


@dataclass(frozen=True, slots=True)
class Answer:
    version: int
    chosen: Chosen
    run_id: UUID | None  # None for stock
    snapshot_id: UUID  # of the demand history that the run was made from, or of the balances
    balances_on: date | None
    bucket: Bucket | None  # of the periods in the rows
    rows: tuple[AnswerRow, ...]
    truncated: bool  # whether the limit left rows out
    plan: PlanRead | None = None


async def query_metrics(
    unit_of_work: UnitOfWork,
    serving: Serving,
    context: TenantContext,
    permissions: Set[Permission],
    models: SemanticModels,
    sources: QuerySources,
    plans: PlanSource,
    query: MetricQuery,
    run_id: UUID | None = None,
    plan_version_id: UUID | None = None,
) -> Answer:
    """The numbers asked for, of the caller's tenant. Raises `InvalidMetricQuery`, `Forbidden` when the caller lacks the
    permission of a metric, `MetricQueryTooLarge`, `ServingBusy`, and what `sources` and `plans` raise when there is no
    data."""
    chosen = choose(models, query)
    if lacking := sorted(chosen.permissions - permissions):
        raise Forbidden(f"these metrics need {', '.join(lacking)}")
    if chosen.source is Source.PLAN:
        if run_id is not None:
            raise InvalidMetricQuery("a plan has a run of its own: leave `run_id` out")
        with _in_our_words(), metric_reads.within_limits():
            plan = await plans.plan(unit_of_work, serving, context, plan_version_id, _question(chosen))
        snapshot_id = await sources.snapshot_of(unit_of_work, context, plan.run_id)
        answer = _answer(query, chosen, _planned(plan.rows), plan.run_id, snapshot_id, None, Bucket(plan.bucket.value))
        return replace(answer, plan=PlanRead(plan.version_id, plan.seq, plan.pending))
    if plan_version_id is not None:
        raise InvalidMetricQuery(f"{chosen.source.value} metrics are of no plan: leave `plan_version_id` out")
    if chosen.source is Source.STOCK:
        if run_id is not None:
            raise InvalidMetricQuery("stock is of no run: leave `run_id` out")
        balances = await sources.newest_balances(serving, context)
        rows = _read(chosen, await metric_reads.read(serving, context, chosen, balances.snapshot_id, None))
        if not await sources.still_listed(serving, context, balances.snapshot_id):
            raise ServingBusy("newer balances replaced these meanwhile; try again")
        return _answer(query, chosen, rows, None, balances.snapshot_id, balances.day, None)
    run = await sources.run(unit_of_work, context, run_id)
    own = Bucket(run.bucket)
    check_series(chosen, run.keys, own)
    found = None
    if chosen.source is Source.FORECAST:
        with _in_our_words(), metric_reads.within_limits():
            found = await plans.run(unit_of_work, serving, context, run.run_id, _question(chosen))
    if found is not None:  # an empty code is a value of the data here, as it is in the rows by period
        rows = [(tuple(code or "" for code in codes), values) for codes, values in _planned(found)]
    else:
        data = run.run_id if chosen.source is Source.FORECAST else run.snapshot_id
        rows = _read(chosen, await metric_reads.read(serving, context, chosen, data, own))
    return _answer(query, chosen, rows, run.run_id, run.snapshot_id, None, query.bucket or own)


type _Row = tuple[tuple[str | None, ...], tuple[float | None, ...]]  # by dimension and by metric


def _read(chosen: Chosen, rows: list[dict[str, object]]) -> list[_Row]:
    return [
        (
            tuple(str(row[f"d{place}"]) for place in range(len(chosen.dimensions))),
            tuple(_number(row[f"m{place}"]) for place in range(len(chosen.metrics))),
        )
        for row in rows
    ]


def _planned(rows: tuple[planning.AnswerRow, ...]) -> list[_Row]:
    return [(row.codes, row.values) for row in rows]


def _question(chosen: Chosen) -> planning.Question:
    """The query in the planning module's words: one row more than the limit, to tell whether there are more."""
    types = [codes for one, codes in chosen.filters if one.column == DEMAND_TYPE]
    return planning.Question(
        # The forecast of a run is what a plan calls `statistical`.
        measures=tuple(
            planning.Measure.STATISTICAL if chosen.source is Source.FORECAST else planning.Measure(one.column)
            for one in chosen.metrics
        ),
        by=tuple(_key(one) for one in chosen.dimensions),
        filters=tuple(
            planning.Filter(_level(one), codes) for one, codes in chosen.filters if one.column != DEMAND_TYPE
        ),
        demand_types=types[0] if types else None,
        bucket=None if chosen.bucket is None else planning.Bucket(chosen.bucket.value),
        first=chosen.first,
        last=chosen.last,
        order_by=chosen.order_by,
        limit=chosen.limit + 1,
        max_rows_read=metric_reads.MAX_ROWS_READ,
    )


def _key(dimension: Dimension) -> planning.Level | planning.Key:
    keys = {PERIOD: planning.Key.PERIOD, DEMAND_TYPE: planning.Key.DEMAND_TYPE}
    return keys.get(dimension.column) or _level(dimension)


def _level(dimension: Dimension) -> planning.Level:
    member = MEMBERS.get(dimension.column)
    hierarchy, level = LEVELS[dimension.column] if member is None else (member, 1)
    return planning.Level(planning.Hierarchy(hierarchy), level)


@contextmanager
def _in_our_words() -> Iterator[None]:
    """The planning module refuses a question as it refuses one of the grid."""
    try:
        yield
    except planning.InvalidGridQuery as error:
        raise InvalidMetricQuery(str(error)) from error


def _answer(
    query: MetricQuery,
    chosen: Chosen,
    rows: list[_Row],
    run_id: UUID | None,
    snapshot_id: UUID,
    balances_on: date | None,
    bucket: Bucket | None,
) -> Answer:
    shown = tuple(
        AnswerRow(
            {one.name: code for one, code in zip(chosen.dimensions, codes, strict=True)},
            {one.name: value for one, value in zip(chosen.metrics, values, strict=True)},
        )
        for codes, values in rows[: chosen.limit]
    )
    return Answer(
        query.version, chosen, run_id, snapshot_id, balances_on, bucket, shown, truncated=len(rows) > chosen.limit
    )


def _number(value: object) -> float | None:
    return None if value is None else float(str(value))
