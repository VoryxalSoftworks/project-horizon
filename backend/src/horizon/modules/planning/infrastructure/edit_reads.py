"""What an edit reads of the serving store (issues #431 and #31, 02-data-platform §4.3): the values of its scope, the
rows it adds, and those of an undo and of a fold. All are read as the tenant's reader, one row per series and a slice
of the series at a time, so that no query meets the reader's limits however large the plan is (issue #477). The SQL is
put together from fixed pieces.

An edit that meets a lock (issue #506) takes queries of its own, `_around` and those on it, which know of each cell of a
series whether it is locked. One that meets none sends the queries it sent before there were locks."""

from __future__ import annotations

import math
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from uuid import UUID

from horizon.core.clickhouse import Row, Value
from horizon.core.clickhouse_loads import COLUMNS
from horizon.core.data_scope import own_part
from horizon.modules.planning.domain.edits import (
    ROUNDING,
    ZERO,
    Basis,
    Change,
    Effect,
    Operation,
    Progress,
    Rule,
    Span,
    Totals,
    parts_among,
)
from horizon.modules.planning.domain.errors import GridNotReady
from horizon.modules.planning.domain.grid import Hierarchy
from horizon.modules.planning.infrastructure.grid_reads import Applied, added_parts, condition
from horizon.modules.planning.infrastructure.lock_reads import Held, covering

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
    history: bool = False  # whether what its series sold is loaded
    held: Held | None = None  # the locks that the edit meets, by its own periods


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
    params: dict[str, Value] = {}
    scope = "" if change is None else _scope(change, numbers.hierarchies, params)
    return await cut_run(ask, numbers.run_id, numbers.forecast_table, most, scope, params)


async def cut_run(
    ask: Ask, run_id: UUID, forecast_table: str, most: int, scope: str, params: dict[str, Value]
) -> list[Slice]:
    """Slices of about `most` series, and under three times as many, of those of the run that pass `scope`."""
    params |= {"run": run_id, "most": most}
    rows = await ask(
        "SELECT min(item_code) AS first, max(item_code) AS last, sum(series) AS series FROM ("  # noqa: S608 - fixed pieces
        "SELECT item_code, series, intDiv(sum(series) OVER (ORDER BY item_code) - 1, {most:UInt64}) AS place FROM ("
        f"SELECT item_code, count() AS series FROM {forecast_table} WHERE run_id = {{run:UUID}}{scope} "
        "GROUP BY item_code)) GROUP BY place ORDER BY place",
        params,
    )
    return [one for row in rows for one in split(str(row["first"]), str(row["last"]), int(str(row["series"])), most)]


def _scope(change: Change, hierarchies: Mapping[Hierarchy, UUID], params: dict[str, Value]) -> str:
    where = [condition(one, hierarchies, f"c{place}", params) for place, one in enumerate(change.scope)]
    if change.demand_type is not None:
        where.append("demand_type = {demand_type:String}")
        params["demand_type"] = change.demand_type.value
    # An edit is inside its author's data scope (`application.inside`), so this leaves nothing of it out. The worker
    # that applies it has no scope.
    where += own_part(hierarchies, params)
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
_SOLD = "weight > 0"  # and whether it has a part in what is shared by weight


def _weights(numbers: Numbers, change: Change, part: Slice, params: dict[str, Value]) -> str:
    """The weight of each series of the slice that has a history: what it sold in the periods before the plan that the
    edit names, or in all that are loaded. Returns that are more than the sales weigh nothing."""
    scope = _scope(change, numbers.hierarchies, params) + part.where(params)
    params["looked"] = change.reference_periods or 0
    sold = "arraySum(if({looked:UInt32} = 0, sold, arraySlice(sold, -toInt32({looked:UInt32}))))"
    return (
        f"SELECT series_id, if({sold} > {ZERO!r}, {sold}, 0.) AS weight FROM history_series_by_code "  # noqa: S608
        f"WHERE run_id = {{run:UUID}}{scope}"
    )


async def read_scope(
    ask: Ask, numbers: Numbers, change: Change, span: Span, slices: Sequence[Slice]
) -> tuple[list[Totals], Sequence[float]]:
    """What `effect` needs to know of the scope: its totals, by slice, and its shape over the periods. Raises
    GridNotReady when that takes a history that is not loaded."""
    if numbers.held is not None:
        return await _read_around(ask, numbers, change, span, slices)
    history = change.rule is Rule.REFERENCE
    totals = [await read_totals(ask, numbers, change, span, part, history=history) for part in slices]
    whole = Totals.of(totals)
    if change.rule is Rule.PROPORTIONAL and change.operation is not Operation.SCALE and whole.series and whole.at_zero:
        totals = [await read_totals(ask, numbers, change, span, part, history=True) for part in slices]
    if change.rule not in (Rule.EQUAL, Rule.REFERENCE) or whole.at_zero:
        return totals, [0.0] * span.length
    return totals, await _shape(ask, numbers, change, span, slices, whole)


async def _shape(
    ask: Ask, numbers: Numbers, change: Change, span: Span, slices: Sequence[Slice], whole: Totals
) -> Sequence[float]:
    """What the scope has in each period of the edit: of the plan or, where that is zero, of the forecast."""
    values = "now" if whole.current > ZERO else "was"
    found = []
    for part in slices:
        rows, params = _rows(numbers, change, span, part, "series_id", "arrayWithConstant({length:UInt32}, 0.)", "{}")
        (row,) = await ask(f"SELECT sumForEach({values}) AS shape FROM ({rows})", params)  # noqa: S608 - fixed pieces
        found.append([float(one) for one in row["shape"]])  # type: ignore[attr-defined]
    return [math.fsum(period) for period in zip(*(one for one in found if one), strict=True)]


async def read_totals(
    ask: Ask, numbers: Numbers, change: Change, span: Span, part: Slice, *, history: bool = False
) -> Totals:
    """Those of the slice. The periods of a row are added up first, so that the store holds a few numbers per series.
    With `history`, also what the series sold."""
    if history and not numbers.history:
        raise GridNotReady("the edit is shared by what the series sold, which is not loaded yet", retry_after=3)
    rows, params = _rows(numbers, change, span, part, "series_id", "0.", "arraySum({})")
    joined, sold = "", ""
    if history:
        joined = f" ANY LEFT JOIN ({_weights(numbers, change, part, params)}) AS past USING (series_id)"
        sold = f", sum(weight) AS sold_total, countIf({_SOLD}) AS sellers, countIf({_SOLD} AND {_SELLS}) AS both"
    (row,) = await ask(
        f"SELECT count() AS series, sumIf(current, {_SELLS}) AS current_total, "  # noqa: S608
        f"sum(statistical) AS statistical_total, countIf({_SELLS}) AS selling, "
        f"countIf({_FORECAST}) AS forecast{sold} FROM ("
        f"SELECT series_id, sum(was) AS statistical, sum(now) AS current, sum(size) AS size "
        f"FROM ({rows}) GROUP BY series_id) AS plan{joined}",
        params,
    )
    return Totals(
        int(str(row["series"])),
        float(str(row["current_total"])),
        float(str(row["statistical_total"])),
        int(str(row["selling"])),
        int(str(row["forecast"])),
        float(str(row.get("sold_total", 0))),
        int(str(row.get("sellers", 0))),
        int(str(row.get("both", 0))),
    )


def added_rows(
    numbers: Numbers, change: Change, span: Span, found: Effect, part: Slice
) -> tuple[str, dict[str, Value]]:
    """The query for the rows that the edit adds in the slice: for each series it changes, the amount for every period
    of the run, zero outside its own."""
    if numbers.held is not None:
        return _added_around(numbers, change, span, found, part)
    if change.rule is None:
        return _added_without_a_rule(numbers, change, span, found, part)
    params: dict[str, Value] = {
        "run": numbers.run_id,
        "zero": numbers.progress.zero,
        "rounding": ROUNDING,
        "first": span.skipped + 1,
        "length": span.length,
        "before": span.skipped,
        "after": numbers.periods - span.skipped - span.length,
        "shares": list(found.shares),
    }
    scope = _scope(change, numbers.hierarchies, params) + part.where(params)
    rows = _placed(numbers, scope, params)
    weighed = "1. AS weight"
    joined = ""
    match found.basis:
        case Basis.CONSENSUS:
            changed, amount = _SELLS, "arrayMap(value -> value * {shares:Array(Float64)}[1] - value, plan_values)"
        case Basis.STATISTICAL:
            changed = _FORECAST
            amount = (
                "arrayMap((value, own) -> own * {shares:Array(Float64)}[1] - value, plan_values, "
                f"{_in_order('arrayFilter(one -> one.1 = 0, parts)')})"
            )
        case Basis.HISTORY | Basis.EQUAL:
            if found.basis is Basis.HISTORY:
                joined = f" ANY LEFT JOIN ({_weights(numbers, change, part, params)}) AS past USING (series_id)"
                weighed = "past.weight AS weight"
            gets = f"({_SOLD} AND arrayExists(share -> share > 0, {{shares:Array(Float64)}}))"
            changed = f"({gets} OR {_SELLS})" if change.replaces else gets
            taken = " - value" if change.replaces else ""
            amount = f"arrayMap((share, value) -> weight * share{taken}, {{shares:Array(Float64)}}, plan_values)"
    sql = (
        f"SELECT series_id, {COLUMNS}, arrayConcat(arrayWithConstant({{before:UInt32}}, 0.), {amount}, "  # noqa: S608
        f"arrayWithConstant({{after:UInt32}}, 0.)) AS added FROM (SELECT plan.*, {weighed} FROM ("
        f"SELECT series_id, {COLUMNS}, arraySort(one -> one.1, groupArray((place, amounts))) AS parts, "
        f"{_in_order('parts')} AS plan_values, arraySum(plan_values) AS current, "
        "arraySum(arrayMap(one -> arraySum(arrayMap(value -> abs(value), one.2)), parts)) AS size, "
        "arraySum(arrayMap(one -> if(one.1 = 0, arraySum(one.2), 0.), parts)) AS statistical "
        f"FROM ({rows}) GROUP BY series_id, {COLUMNS}) AS plan{joined}) WHERE {changed}"
    )
    return sql, params


def _placed(numbers: Numbers, scope: str, params: dict[str, Value]) -> str:
    """The rows of the forecast and of the edits in the scope, each with its place in the order they are added up in.
    A series is added up in one order, or its last bits would not be the same each time: the forecast, whose rows of a
    series have different periods, then the fold, then the edits after it by `seq`."""
    edits = "".join(
        f" UNION ALL SELECT series_id, {COLUMNS}, seq AS place, "  # noqa: S608 - fixed pieces
        f"arraySlice(added, {{first:UInt32}}, {{length:UInt32}}) AS amounts FROM {table} WHERE {of}{scope}"
        for table, of in added_parts(Applied(numbers.version_id, numbers.progress), params)
    )
    return (
        f"SELECT series_id, {COLUMNS}, toUInt32(0) AS place, "  # noqa: S608
        f"arraySlice(forecast, {{first:UInt32}}, {{length:UInt32}}) AS amounts FROM {numbers.forecast_table} "
        f"WHERE run_id = {{run:UUID}}{scope}{edits}"
    )


def _in_order(parts: str) -> str:
    """The arrays of these pairs of a place and an array, in their order, added up by period."""
    return f"arrayReduce('sumForEach', arrayMap(one -> one.2, {parts}))"


def _added_without_a_rule(
    numbers: Numbers, change: Change, span: Span, found: Effect, part: Slice
) -> tuple[str, dict[str, Value]]:
    """`added_rows` for an edit from before there were rules (issue #107): the query that made its rows, so that a
    replay gives them back as it did then."""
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


# ---- around locks --------------------------------------------------------------------------------------------- #


def _around(
    numbers: Numbers, held: Held, change: Change, span: Span, part: Slice, weigh: Basis | None = None
) -> tuple[str, dict[str, Value]]:
    """One row per series of the slice. By period: `plan_values` and `own`, its values in the plan and in the forecast,
    and `open`, whether it is not locked there. `current`, `size` and `statistical` are what `_SELLS` and `_FORECAST`
    look at, of the open periods only. `weight` is what the series weighs by `weigh`, history or equal shares."""
    params: dict[str, Value] = {
        "run": numbers.run_id,
        "zero": numbers.progress.zero,
        "rounding": ROUNDING,
        "first": span.skipped + 1,
        "length": span.length,
        "held": held.at,
    }
    scope = _scope(change, numbers.hierarchies, params) + part.where(params)
    joins, covers = covering(held.locks, numbers.hierarchies, params)
    weight = "1."
    if weigh is Basis.HISTORY:
        joins += f" ANY LEFT JOIN ({_weights(numbers, change, part, params)}) AS past USING (series_id)"
        weight = "past.weight"
    in_open = "arrayMap((value, is_open) -> if(is_open, {}, 0.), {}, open)"
    sql = (
        f"SELECT *, {in_open.format('value', 'plan_values')} AS open_values, "  # noqa: S608 - fixed pieces
        f"{in_open.format('value', 'own')} AS open_own, arraySum(open_values) AS current, "
        f"arraySum(arrayMap(one -> arraySum({in_open.format('abs(value)', 'one.2')}), parts)) AS size, "
        "arraySum(open_own) AS statistical FROM ("
        f"SELECT series_id, {COLUMNS}, parts, plan_values, own, {weight} AS weight, {covers} AS covered, "
        "arrayMap(locks -> bitAnd(covered, locks) = 0, {held:Array(UInt256)}) AS open FROM ("
        f"SELECT series_id, {COLUMNS}, arraySort(one -> one.1, groupArray((place, amounts))) AS parts, "
        f"{_in_order('parts')} AS plan_values, {_in_order('arrayFilter(one -> one.1 = 0, parts)')} AS own "
        f"FROM ({_placed(numbers, scope, params)}) GROUP BY series_id, {COLUMNS}) AS plan{joins})"
    )
    return sql, params


_OPEN = "has(open, 1)"
_GETS = f"({_SOLD} AND arrayExists((is_open, share) -> is_open AND share > 0, open, {{shares:Array(Float64)}}))"


async def _read_around(
    ask: Ask, numbers: Numbers, change: Change, span: Span, slices: Sequence[Slice]
) -> tuple[list[Totals], Sequence[float]]:
    """`read_scope` for an edit that meets locks. What is shared by weight is shared in each period between the series
    that are open there, so the weights are added up by period, and a period that has no part gives nothing."""
    totals = [await _totals_around(ask, numbers, change, span, part) for part in slices]
    whole = Totals.of(totals)
    ways: tuple[Basis, ...] = ()
    if change.rule is Rule.EQUAL:
        ways = (Basis.EQUAL,)
    elif change.rule is Rule.REFERENCE:
        ways = (Basis.HISTORY,)
    elif change.rule is Rule.PROPORTIONAL and change.operation is not Operation.SCALE and whole.at_zero:
        ways = (Basis.HISTORY, Basis.EQUAL)
    shape: Sequence[float] = [0.0] * span.length
    if not whole.series:
        return totals, shape
    for weigh in ways:
        if weigh is Basis.HISTORY and not numbers.history:
            raise GridNotReady("the edit is shared by what the series sold, which is not loaded yet", retry_after=3)
        values = "open_values" if whole.current > ZERO else "open_own"
        found = [await _shape_around(ask, numbers, change, span, part, weigh, values) for part in slices]
        shape, takers = ([math.fsum(one) for one in zip(*lines, strict=True)] for lines in zip(*found, strict=True))
        if any(takers):
            gives = [float(part > 0) for part in parts_among(shape, takers)]
            return [
                await _totals_around(ask, numbers, change, span, part, weigh, gives, weights)
                for part, (_, weights) in zip(slices, found, strict=True)
            ], shape
    return totals, shape


async def _shape_around(
    ask: Ask, numbers: Numbers, change: Change, span: Span, part: Slice, weigh: Basis, values: str
) -> tuple[list[float], list[float]]:
    """What the open cells of the slice have in each period, and the weights that take part there."""
    if numbers.held is None:
        raise ValueError("an edit that meets no lock has no cells to leave out")
    rows, params = _around(numbers, numbers.held, change, span, part, weigh)
    (row,) = await ask(
        f"SELECT sumForEach({values}) AS shape, "  # noqa: S608 - fixed pieces
        f"sumForEach(arrayMap(is_open -> if(is_open, weight, 0.), open)) AS takers FROM ({rows})",
        params,
    )
    empty = [0.0] * span.length
    return _floats(row["shape"]) or empty, _floats(row["takers"]) or empty


async def _totals_around(
    ask: Ask,
    numbers: Numbers,
    change: Change,
    span: Span,
    part: Slice,
    weigh: Basis | None = None,
    gives: Sequence[float] = (),
    takers: Sequence[float] = (),
) -> Totals:
    """Those of the slice. With `weigh`, also the series that get something: those with a weight and an open cell in a
    period that `gives`."""
    if numbers.held is None:
        raise ValueError("an edit that meets no lock has no cells to leave out")
    rows, params = _around(numbers, numbers.held, change, span, part, weigh)
    sold = ""
    if weigh is not None:
        params["shares"] = gives
        sold = f", sumIf(weight, {_GETS}) AS taken, countIf({_GETS}) AS sellers, countIf({_GETS} AND {_SELLS}) AS both"
    locked = "sum(arraySum(arrayMap((value, is_open) -> if(is_open, 0., value), {}, open)))"
    (row,) = await ask(
        f"SELECT countIf({_OPEN}) AS series, sumIf(current, {_SELLS}) AS current_total, "  # noqa: S608
        f"sum(statistical) AS statistical_total, countIf({_SELLS}) AS selling, countIf({_FORECAST}) AS forecast, "
        f"{locked.format('plan_values')} AS locked, {locked.format('own')} AS locked_statistical, "
        f"countIf(NOT {_OPEN}) AS locked_whole, countIf({_OPEN} AND has(open, 0)) AS locked_partly{sold} FROM ({rows})",
        params,
    )
    return Totals(
        int(str(row["series"])),
        float(str(row["current_total"])),
        float(str(row["statistical_total"])),
        int(str(row["selling"])),
        int(str(row["forecast"])),
        float(str(row["taken"])) if weigh is Basis.HISTORY else 0.0,
        int(str(row.get("sellers", 0))),
        int(str(row.get("both", 0))),
        float(str(row["locked"])),
        float(str(row["locked_statistical"])),
        int(str(row["locked_whole"])),
        int(str(row["locked_partly"])),
        tuple(takers),
    )


def _added_around(
    numbers: Numbers, change: Change, span: Span, found: Effect, part: Slice
) -> tuple[str, dict[str, Value]]:
    """`added_rows` for an edit that meets locks: a locked cell gets exactly zero."""
    if numbers.held is None:
        raise ValueError("an edit that meets no lock has no cells to leave out")
    weigh = found.basis if found.basis in (Basis.HISTORY, Basis.EQUAL) else None
    rows, params = _around(numbers, numbers.held, change, span, part, weigh)
    params |= {
        "before": span.skipped,
        "after": numbers.periods - span.skipped - span.length,
        "shares": list(found.shares),
    }
    in_open = "arrayMap((is_open, value, other) -> if(is_open, {}, 0.), open, plan_values, {})"
    if found.basis is Basis.CONSENSUS:
        changed = _SELLS
        amount = in_open.format("value * {shares:Array(Float64)}[1] - value", "plan_values")
    elif found.basis is Basis.STATISTICAL:
        changed, amount = _FORECAST, in_open.format("other * {shares:Array(Float64)}[1] - value", "own")
    else:
        changed = f"({_GETS} OR {_SELLS})" if change.replaces else _GETS
        taken = " - value" if change.replaces else ""
        amount = in_open.format(f"weight * other{taken}", "{shares:Array(Float64)}")
    sql = (
        f"SELECT series_id, {COLUMNS}, arrayConcat(arrayWithConstant({{before:UInt32}}, 0.), {amount}, "  # noqa: S608
        f"arrayWithConstant({{after:UInt32}}, 0.)) AS added FROM ({rows}) WHERE {changed}"
    )
    return sql, params


def _floats(value: object) -> list[float]:
    if not isinstance(value, list):
        raise TypeError("expected an array")
    return [float(one) for one in value]


def undone_rows(version_id: UUID, seq: int, part: Slice) -> tuple[str, dict[str, Value]]:
    """The query for the rows of an undo in the slice: what the edit `seq` added, taken away."""
    params: dict[str, Value] = {"version": version_id, "seq": seq}
    sql = (
        f"SELECT series_id, {COLUMNS}, arrayMap(value -> 0 - value, added) AS added FROM plan_edits_all "  # noqa: S608
        f"WHERE plan_version_id = {{version:UUID}} AND seq = {{seq:UInt32}}{part.where(params)}"
    )
    return sql, params


def folded_rows(version_id: UUID, done: Progress, part: Slice) -> tuple[str, dict[str, Value]]:
    """The query for a fold in the slice: what the edits up to `done` add, one row per series, each added up in the
    order of the edits."""
    params: dict[str, Value] = {}
    items = part.where(params)
    parts = " UNION ALL ".join(
        f"SELECT series_id, {COLUMNS}, seq AS place, added AS amounts FROM {table} WHERE {of}{items}"  # noqa: S608
        for table, of in added_parts(Applied(version_id, done), params)
    )
    in_order = _in_order("arraySort(one -> one.1, groupArray((place, amounts)))")
    sql = f"SELECT series_id, {COLUMNS}, {in_order} AS added FROM ({parts}) GROUP BY series_id, {COLUMNS}"  # noqa: S608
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


async def sum_added(ask: Ask, version_id: UUID, seq: int) -> float:
    """What all the rows of an edit add."""
    (row,) = await ask(
        "SELECT sum(arraySum(added)) AS added FROM plan_edits_all "
        "WHERE plan_version_id = {version:UUID} AND seq = {seq:UInt32}",
        {"version": version_id, "seq": seq},
    )
    return float(str(row["added"]))
