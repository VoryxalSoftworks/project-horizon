"""What an edit reads of the serving store (issues #431 and #31, 02-data-platform §4.3): the values of its scope, the
rows it adds, and those of an undo and of a fold. All are read as the tenant's reader, one row per series; the SQL is
put together from fixed pieces."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from uuid import UUID

from horizon.core.clickhouse import Row, Value
from horizon.core.clickhouse_loads import COLUMNS
from horizon.modules.planning.domain.edits import Basis, Change, Effect, Progress, Span, Totals
from horizon.modules.planning.domain.grid import Hierarchy
from horizon.modules.planning.infrastructure.grid_reads import Applied, added_parts, condition

Ask = Callable[[str, Mapping[str, Value]], Awaitable[list[Row]]]  # a query as the tenant's reader


@dataclass(frozen=True, slots=True)
class Numbers:
    """The numbers of a plan version after some of its edits."""

    version_id: UUID
    run_id: UUID
    hierarchies: Mapping[Hierarchy, UUID]
    periods: int  # the run's
    progress: Progress
    forecast_table: str  # the run's (`RunPeriods.forecast_table`)


def _by_series(numbers: Numbers, change: Change, span: Span) -> tuple[str, dict[str, Value]]:
    """One row per series of the scope: `was`, its statistical values in the span, and `now`, those of the plan. A
    series may have several rows in either table."""
    params: dict[str, Value] = {
        "run": numbers.run_id,
        "zero": numbers.progress.zero,
        "first": span.skipped + 1,
        "length": span.length,
    }
    where = [condition(one, numbers.hierarchies, f"c{place}", params) for place, one in enumerate(change.scope)]
    if change.demand_type is not None:
        where.append("demand_type = {demand_type:String}")
        params["demand_type"] = change.demand_type.value
    scope = "".join(f" AND {one}" for one in where)
    part = "arraySlice({}, {{first:UInt32}}, {{length:UInt32}})"
    forecast, added = part.format("forecast"), part.format("added")
    edits = "".join(
        f" UNION ALL SELECT series_id, {COLUMNS}, arrayWithConstant({{length:UInt32}}, 0.) AS was, {added} AS now "  # noqa: S608
        f"FROM {table} WHERE {of}{scope}"
        for table, of in added_parts(Applied(numbers.version_id, numbers.progress), params)
    )
    sql = (
        f"SELECT series_id, {COLUMNS}, sumForEach(was) AS was, sumForEach(now) AS now FROM ("  # noqa: S608 - fixed pieces
        f"SELECT series_id, {COLUMNS}, {forecast} AS was, was AS now FROM {numbers.forecast_table} "
        f"WHERE run_id = {{run:UUID}}{scope}{edits}) GROUP BY series_id, {COLUMNS}"
    )
    return sql, params


def _sells(values: str) -> str:
    """Whether a series of `_by_series` is not at zero in these values."""
    return f"arraySum({values}) > {{zero:Float64}}"


async def read_totals(ask: Ask, numbers: Numbers, change: Change, span: Span) -> Totals:
    by_series, params = _by_series(numbers, change, span)
    (row,) = await ask(
        f"SELECT count() AS series, sumIf(arraySum(now), {_sells('now')}) AS current, "  # noqa: S608
        f"sum(arraySum(was)) AS statistical, countIf({_sells('now')}) AS selling, countIf({_sells('was')}) AS forecast "
        f"FROM ({by_series})",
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
        f"arrayWithConstant({{after:UInt32}}, 0.)) AS added FROM ({by_series}) WHERE {_sells(source)}"
    )
    return sql, params


def undone_rows(version_id: UUID, seq: int) -> tuple[str, dict[str, Value]]:
    """The query for the rows of an undo: what the edit `seq` added, taken away."""
    sql = (
        f"SELECT series_id, {COLUMNS}, arrayMap(value -> 0 - value, added) AS added FROM plan_edits_all "  # noqa: S608
        "WHERE plan_version_id = {version:UUID} AND seq = {seq:UInt32}"
    )
    return sql, {"version": version_id, "seq": seq}


def folded_rows(version_id: UUID, done: Progress) -> tuple[str, dict[str, Value]]:
    """The query for a fold: what the edits up to `done` add, one row per series."""
    params: dict[str, Value] = {}
    parts = " UNION ALL ".join(
        f"SELECT series_id, {COLUMNS}, added AS amounts FROM {table} WHERE {of}"  # noqa: S608
        for table, of in added_parts(Applied(version_id, done), params)
    )
    sql = f"SELECT series_id, {COLUMNS}, sumForEach(amounts) AS added FROM ({parts}) GROUP BY series_id, {COLUMNS}"  # noqa: S608
    return sql, params


async def count_of(ask: Ask, sql: str, params: Mapping[str, Value]) -> int:
    """How many rows a query has."""
    (row,) = await ask(f"SELECT count() AS n FROM ({sql})", params)  # noqa: S608
    return int(str(row["n"]))


async def count_added(ask: Ask, table: str, version_id: UUID, seq: int) -> int:
    """The rows of an edit in `plan_edits`, or of a fold in `plan_folds`."""
    (row,) = await ask(
        f"SELECT count() AS n FROM {table}_all WHERE plan_version_id = {{version:UUID}} AND seq = {{seq:UInt32}}",  # noqa: S608
        {"version": version_id, "seq": seq},
    )
    return int(str(row["n"]))
