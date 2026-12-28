"""Answers a metric query (issue #135): looks up its names, checks the permission of each metric, finds the data it is
about and reads it as the caller's tenant. The route and the copilot's tools both come through here."""

from __future__ import annotations

from collections.abc import Mapping, Set
from dataclasses import dataclass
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
    Bucket,
    Chosen,
    MetricQuery,
    SemanticModels,
    Source,
    check_series,
    choose,
)
from horizon.modules.copilot.infrastructure import metric_reads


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


@dataclass(frozen=True, slots=True)
class AnswerRow:
    dimensions: Mapping[str, str]
    values: Mapping[str, float | None]  # None: no row of the data has the number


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


async def query_metrics(
    unit_of_work: UnitOfWork,
    serving: Serving,
    context: TenantContext,
    permissions: Set[Permission],
    models: SemanticModels,
    sources: QuerySources,
    query: MetricQuery,
    run_id: UUID | None = None,
) -> Answer:
    """The numbers asked for, of the caller's tenant. Raises `InvalidMetricQuery`, `Forbidden` when the caller lacks the
    permission of a metric, `MetricQueryTooLarge`, `ServingBusy`, and what `sources` raises when there is no data."""
    chosen = choose(models, query)
    if lacking := sorted(chosen.permissions - permissions):
        raise Forbidden(f"these metrics need {', '.join(lacking)}")
    if chosen.source is Source.STOCK:
        if run_id is not None:
            raise InvalidMetricQuery("stock is of no run: leave `run_id` out")
        balances = await sources.newest_balances(serving, context)
        rows = await metric_reads.read(serving, context, chosen, balances.snapshot_id, None)
        if not await sources.still_listed(serving, context, balances.snapshot_id):
            raise ServingBusy("newer balances replaced these meanwhile; try again")
        return _answer(query, chosen, rows, None, balances.snapshot_id, balances.day, None)
    run = await sources.run(unit_of_work, context, run_id)
    own = Bucket(run.bucket)
    check_series(chosen, run.keys, own)
    data = run.run_id if chosen.source is Source.FORECAST else run.snapshot_id
    rows = await metric_reads.read(serving, context, chosen, data, own)
    return _answer(query, chosen, rows, run.run_id, run.snapshot_id, None, query.bucket or own)


def _answer(
    query: MetricQuery,
    chosen: Chosen,
    rows: list[dict[str, object]],
    run_id: UUID | None,
    snapshot_id: UUID,
    balances_on: date | None,
    bucket: Bucket | None,
) -> Answer:
    shown = tuple(
        AnswerRow(
            {one.name: str(row[f"d{place}"]) for place, one in enumerate(chosen.dimensions)},
            {one.name: _number(row[f"m{place}"]) for place, one in enumerate(chosen.metrics)},
        )
        for row in rows[: chosen.limit]
    )
    return Answer(
        query.version, chosen, run_id, snapshot_id, balances_on, bucket, shown, truncated=len(rows) > chosen.limit
    )


def _number(value: object) -> float | None:
    return None if value is None else float(str(value))
