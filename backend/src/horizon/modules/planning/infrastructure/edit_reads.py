"""What an edit reads of the serving store (issue #431, 02-data-platform §4.3): the values of its scope, and the rows
it adds. Both are read as the tenant's reader, one row per series; the SQL is put together from fixed pieces."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from uuid import UUID

from horizon.core.clickhouse import Row, Value
from horizon.core.clickhouse_loads import COLUMNS
from horizon.modules.planning.domain.edits import ZERO, Basis, Change, Effect, Progress, Span, Totals
from horizon.modules.planning.domain.grid import Hierarchy
from horizon.modules.planning.infrastructure.grid_reads import condition

Ask = Callable[[str, Mapping[str, Value]], Awaitable[list[Row]]]  # a query as the tenant's reader


@dataclass(frozen=True, slots=True)
class Numbers:
    """The numbers of a plan version after some of its edits."""

    version_id: UUID
    run_id: UUID
    hierarchies: Mapping[Hierarchy, UUID]
    periods: int  # the run's
    progress: Progress


def _by_series(numbers: Numbers, change: Change, span: Span) -> tuple[str, dict[str, Value]]:
    """One row per series of the scope: `was`, its statistical values in the span, and `now`, those of the plan. A
    series may have several rows in either table."""
    params: dict[str, Value] = {
        "run": numbers.run_id,
        "version": numbers.version_id,
        "seq": numbers.progress.seq,
        "failed": list(numbers.progress.failed),
        "first": span.skipped + 1,
        "length": span.length,
    }
    where = [condition(one, numbers.hierarchies, f"c{place}", params) for place, one in enumerate(change.scope)]
    if change.demand_type is not None:
        where.append("demand_type = {demand_type:String}")
        params["demand_type"] = change.demand_type
    scope = "".join(f" AND {one}" for one in where)
    part = "arraySlice({}, {{first:UInt32}}, {{length:UInt32}})"
    forecast, added = part.format("forecast"), part.format("added")
    sql = (
        f"SELECT series_id, {COLUMNS}, sumForEach(was) AS was, sumForEach(now) AS now FROM ("  # noqa: S608 - fixed pieces
        f"SELECT series_id, {COLUMNS}, {forecast} AS was, was AS now FROM forecast_series "
        f"WHERE run_id = {{run:UUID}}{scope} UNION ALL "
        f"SELECT series_id, {COLUMNS}, arrayWithConstant({{length:UInt32}}, 0.) AS was, {added} AS now FROM plan_edits "
        f"WHERE plan_version_id = {{version:UUID}} AND seq <= {{seq:UInt32}} AND seq NOT IN {{failed:Array(UInt32)}}"
        f"{scope}) GROUP BY series_id, {COLUMNS}"
    )
    return sql, params


async def read_demand_types(ask: Ask, run_id: UUID) -> frozenset[str]:
    """The demand types that the run's series name; the empty string for those that name none."""
    rows = await ask(
        "SELECT DISTINCT toString(demand_type) AS type FROM forecast_series WHERE run_id = {run:UUID}", {"run": run_id}
    )
    return frozenset(str(row["type"]) for row in rows)


async def read_totals(ask: Ask, numbers: Numbers, change: Change, span: Span) -> Totals:
    by_series, params = _by_series(numbers, change, span)
    (row,) = await ask(
        "SELECT count() AS series, sum(arraySum(now)) AS current, sum(arraySum(was)) AS statistical, "  # noqa: S608
        f"countIf(arraySum(now) > {ZERO}) AS selling, countIf(arraySum(was) > {ZERO}) AS forecast FROM ({by_series})",
        params,
    )
    return Totals(
        int(str(row["series"])),
        float(str(row["current"])),
        float(str(row["statistical"])),
        int(str(row["selling"])),
        int(str(row["forecast"])),
    )


def added_rows(numbers: Numbers, change: Change, span: Span, found: Effect) -> tuple[str, dict[str, Value]]:
    """The query for the rows that the edit adds: for each series it changes, the amount for every period of the run,
    zero outside its own."""
    by_series, params = _by_series(numbers, change, span)
    source = "now" if found.basis is Basis.CONSENSUS else "was"
    params |= {"factor": found.factor, "before": span.skipped, "after": numbers.periods - span.skipped - span.length}
    sql = (
        f"SELECT series_id, {COLUMNS}, arrayConcat(arrayWithConstant({{before:UInt32}}, 0.), "  # noqa: S608
        f"arrayMap((basis, value) -> basis * {{factor:Float64}} - value, {source}, now), "
        f"arrayWithConstant({{after:UInt32}}, 0.)) AS added FROM ({by_series}) WHERE arraySum({source}) > {ZERO}"
    )
    return sql, params


async def count_added(ask: Ask, version_id: UUID, seq: int) -> int:
    (row,) = await ask(
        "SELECT count() AS n FROM plan_edits WHERE plan_version_id = {version:UUID} AND seq = {seq:UInt32}",
        {"version": version_id, "seq": seq},
    )
    return int(str(row["n"]))
