"""What an edit reads of the serving store (issues #431 and #31, 02-data-platform §4.3): the values of its scope, the
rows it adds, and those of an undo and of a fold. All are read as the tenant's reader, one row per series and a slice
of the series at a time, so that no query meets the reader's limits however large the plan is (issue #477). The SQL is
put together from fixed pieces."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from uuid import UUID

from horizon.core.clickhouse import Row, Value
from horizon.core.clickhouse_loads import COLUMNS
from horizon.modules.planning.domain.edits import ROUNDING, Basis, Change, Effect, Progress, Span, Totals
from horizon.modules.planning.domain.grid import Hierarchy
from horizon.modules.planning.infrastructure.grid_reads import Applied, added_parts, condition

# Series times periods in one query, and in one insert. Workers that apply one edit at the same time must cut it alike,
# or ClickHouse does not know the inserts of one for repeats of the other's, and a late one counts twice: stop the
# projection workers to change this.
SLICE_CELLS = 5_000_000
SLICE_SERIES = 400_000  # and series: a slice has up to twice as many, and the reader answers 1,000,000 rows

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


@dataclass(frozen=True, slots=True)
class Slice:
    """Some of the series: those of the items from `first` to `last`, which is how the tables are ordered. Where these
    have too many, the part of them whose `series_id` leaves `part` when divided by `parts`."""

    first: str
    last: str
    part: int = 0
    parts: int = 1

    @property
    def name(self) -> str:
        """The same for the same series, and no other's of one edit or fold."""
        return f"{self.first}..{self.last}/{self.part}/{self.parts}"

    def where(self, params: dict[str, Value]) -> str:
        params |= {"slice_first": self.first, "slice_last": self.last}
        items = " AND item_code >= {slice_first:String} AND item_code <= {slice_last:String}"
        if self.parts == 1:
            return items
        params |= {"slice_part": self.part, "slice_parts": self.parts}
        return f"{items} AND series_id % {{slice_parts:UInt32}} = {{slice_part:UInt32}}"


def split(first: str, last: str, series: int, most: int) -> list[Slice]:
    """The slices of these items. An item is not cut before there are twice as many series as wanted: every part of it
    reads all of its rows."""
    parts = 1 if series <= 2 * most else -(-series // most)
    return [Slice(first, last, part, parts) for part in range(parts)]


async def read_slices(ask: Ask, numbers: Numbers, change: Change | None) -> list[Slice]:
    """Slices that hold each series of the change's scope once, or each of the run. They come from the rows of the run
    and its hierarchies alone, which never change, so asking again gives the same."""
    most = max(1, min(SLICE_CELLS // numbers.periods, SLICE_SERIES))
    params: dict[str, Value] = {"run": numbers.run_id, "most": most}
    scope = "" if change is None else _scope(change, numbers.hierarchies, params)
    rows = await ask(
        "SELECT min(item_code) AS first, max(item_code) AS last, sum(series) AS series FROM ("  # noqa: S608 - fixed pieces
        "SELECT item_code, series, intDiv(sum(series) OVER (ORDER BY item_code) - 1, {most:UInt64}) AS place FROM ("
        f"SELECT item_code, count() AS series FROM {numbers.forecast_table} WHERE run_id = {{run:UUID}}{scope} "
        "GROUP BY item_code)) GROUP BY place ORDER BY place",
        params,
    )
    return [one for row in rows for one in split(str(row["first"]), str(row["last"]), int(str(row["series"])), most)]


def _scope(change: Change, hierarchies: Mapping[Hierarchy, UUID], params: dict[str, Value]) -> str:
    where = [condition(one, hierarchies, f"c{place}", params) for place, one in enumerate(change.scope)]
    if change.demand_type is not None:
        where.append("demand_type = {demand_type:String}")
        params["demand_type"] = change.demand_type.value
    return "".join(f" AND {one}" for one in where)


def _rows(
    numbers: Numbers, change: Change, span: Span, part: Slice, columns: str, none: str, values: str
) -> tuple[str, dict[str, Value]]:
    """The rows of the forecast and of the edits in the slice, each with `columns`, and as `was` its statistical values
    in the span, or `none`, as `now` those it gives the plan, and as `size` all that these add or take away. `values`
    is what to keep of the periods of a row. A series may have several rows in either table."""
    params: dict[str, Value] = {
        "run": numbers.run_id,
        "zero": numbers.progress.zero,
        "rounding": ROUNDING,
        "first": span.skipped + 1,
        "length": span.length,
    }
    scope = _scope(change, numbers.hierarchies, params) + part.where(params)
    in_span = [f"arraySlice({name}, {{first:UInt32}}, {{length:UInt32}})" for name in ("forecast", "added")]
    forecast, added = (values.format(one) for one in in_span)
    forecast_size, added_size = (f"arraySum(value -> abs(value), {one}) AS size" for one in in_span)
    edits = "".join(
        f" UNION ALL SELECT {columns}, {none} AS was, {added} AS now, {added_size} FROM {table} WHERE {of}{scope}"  # noqa: S608
        for table, of in added_parts(Applied(numbers.version_id, numbers.progress), params)
    )
    sql = (
        f"SELECT {columns}, {forecast} AS was, was AS now, {forecast_size} FROM {numbers.forecast_table} "  # noqa: S608 - fixed pieces
        f"WHERE run_id = {{run:UUID}}{scope}{edits}"
    )
    return sql, params


# Whether a series is not at zero: by its statistical values, and by those of the plan, whose edits may cancel the
# forecast, and each other, but for what rounding leaves.
_FORECAST = "statistical > {zero:Float64}"
_SELLS = "current > greatest({zero:Float64}, {rounding:Float64} * size)"


async def read_totals(ask: Ask, numbers: Numbers, change: Change, span: Span, part: Slice) -> Totals:
    """Those of the slice. The periods of a row are added up first, so that the store holds three numbers per series."""
    rows, params = _rows(numbers, change, span, part, "series_id", "0.", "arraySum({})")
    (row,) = await ask(
        f"SELECT count() AS series, sumIf(current, {_SELLS}) AS current_total, "  # noqa: S608
        f"sum(statistical) AS statistical_total, countIf({_SELLS}) AS selling, "
        f"countIf({_FORECAST}) AS forecast FROM ("
        f"SELECT series_id, sum(was) AS statistical, sum(now) AS current, sum(size) AS size "
        f"FROM ({rows}) GROUP BY series_id)",
        params,
    )
    return Totals(
        int(str(row["series"])),
        float(str(row["current_total"])),
        float(str(row["statistical_total"])),
        int(str(row["selling"])),
        int(str(row["forecast"])),
    )


def added_rows(
    numbers: Numbers, change: Change, span: Span, found: Effect, part: Slice
) -> tuple[str, dict[str, Value]]:
    """The query for the rows that the edit adds in the slice: for each series it changes, the amount for every period
    of the run, zero outside its own. It changes those that `read_totals` counts, by the same sums."""
    none = "arrayWithConstant({length:UInt32}, 0.)"
    rows, params = _rows(numbers, change, span, part, f"series_id, {COLUMNS}", none, "{}")
    basis, changed = ("now", _SELLS) if found.basis is Basis.CONSENSUS else ("was", _FORECAST)
    params |= {"factor": found.factor, "before": span.skipped, "after": numbers.periods - span.skipped - span.length}
    sql = (
        f"SELECT series_id, {COLUMNS}, arrayConcat(arrayWithConstant({{before:UInt32}}, 0.), "  # noqa: S608
        f"arrayMap((basis, value) -> basis * {{factor:Float64}} - value, basis_values, plan_values), "
        f"arrayWithConstant({{after:UInt32}}, 0.)) AS added FROM ("
        f"SELECT series_id, {COLUMNS}, sumForEach({basis}) AS basis_values, sumForEach(now) AS plan_values, "
        f"sum(arraySum(was)) AS statistical, sum(arraySum(now)) AS current, sum(size) AS size "
        f"FROM ({rows}) GROUP BY series_id, {COLUMNS}) WHERE {changed}"
    )
    return sql, params


def undone_rows(version_id: UUID, seq: int, part: Slice) -> tuple[str, dict[str, Value]]:
    """The query for the rows of an undo in the slice: what the edit `seq` added, taken away."""
    params: dict[str, Value] = {"version": version_id, "seq": seq}
    sql = (
        f"SELECT series_id, {COLUMNS}, arrayMap(value -> 0 - value, added) AS added FROM plan_edits_all "  # noqa: S608
        f"WHERE plan_version_id = {{version:UUID}} AND seq = {{seq:UInt32}}{part.where(params)}"
    )
    return sql, params


def folded_rows(version_id: UUID, done: Progress, part: Slice) -> tuple[str, dict[str, Value]]:
    """The query for a fold in the slice: what the edits up to `done` add, one row per series."""
    params: dict[str, Value] = {}
    items = part.where(params)
    parts = " UNION ALL ".join(
        f"SELECT series_id, {COLUMNS}, added AS amounts FROM {table} WHERE {of}{items}"  # noqa: S608
        for table, of in added_parts(Applied(version_id, done), params)
    )
    sql = f"SELECT series_id, {COLUMNS}, sumForEach(amounts) AS added FROM ({parts}) GROUP BY series_id, {COLUMNS}"  # noqa: S608
    return sql, params


async def count_of(ask: Ask, sql: str, params: Mapping[str, Value]) -> int:
    """How many rows a query has."""
    (row,) = await ask(f"SELECT count() AS n FROM ({sql})", params)  # noqa: S608
    return int(str(row["n"]))


async def count_added(ask: Ask, table: str, version_id: UUID, seq: int, part: Slice | None = None) -> int:
    """The rows of an edit in `plan_edits`, or of a fold in `plan_folds`: all, or those of the slice."""
    params: dict[str, Value] = {"version": version_id, "seq": seq}
    items = "" if part is None else part.where(params)
    (row,) = await ask(
        f"SELECT count() AS n FROM {table}_all "  # noqa: S608 - fixed pieces
        f"WHERE plan_version_id = {{version:UUID}} AND seq = {{seq:UInt32}}{items}",
        params,
    )
    return int(str(row["n"]))
