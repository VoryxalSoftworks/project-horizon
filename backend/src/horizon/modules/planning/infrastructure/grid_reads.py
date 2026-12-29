"""The grid's query in ClickHouse (issue #414, 02-data-platform §4.3). The SQL is put together from the fixed pieces
below; codes, ids and the page travel as parameters, and the tenant's reader sees its own rows only.

It reads one row per series, and the members of the hierarchies it needs. The errors that the ranges of the rows come
from (issue #418) have a row per series too. A run whose series are ordered by code (issue #476) is not read whole when
the query is inside a product node, which the store sees by itself, or for a page of SKUs, which ends with its last."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from uuid import UUID

from horizon.core.clickhouse import Serving, Value
from horizon.core.clickhouse_loads import COLUMNS
from horizon.core.data_scope import own_part
from horizon.core.http.serving import query_serving
from horizon.core.tenancy import TenantContext
from horizon.modules.planning.domain.edits import Progress
from horizon.modules.planning.domain.grid import OUTSIDE, Columns, Filter, GridQuery, Hierarchy, Level
from horizon.modules.planning.domain.locks import Locks
from horizon.modules.planning.infrastructure.lock_reads import MEMBER, Held, covering

type Bounds = tuple[float, float]  # the low one and the high one


@dataclass(frozen=True, slots=True)
class Run:
    id: UUID
    forecast_table: str  # the one it is in
    by_code: bool  # whether that one is ordered by code


@dataclass(frozen=True, slots=True)
class Summed:
    code: str
    series: int
    values: list[float]  # by the forecast's own periods, those shown


@dataclass(frozen=True, slots=True)
class Locked:
    """The locked series of a row, by column."""

    code: str
    whole: tuple[int, ...]  # those with every period of the column locked
    partly: tuple[int, ...]  # those with some of them


@dataclass(frozen=True, slots=True)
class Missed:
    """What the backtest missed, for the series of a row."""

    code: str
    measured: int  # the series with an error at all
    one_series: str  # the id of one of its series: of the only one, in a row of one
    sums: list[float | None]  # by origin and lag; None where none of the series was scored


@dataclass(frozen=True, slots=True)
class Applied:
    """The edits that a plan version's numbers include."""

    version_id: UUID
    progress: Progress


def added_parts(applied: Applied, params: dict[str, Value]) -> list[tuple[str, str]]:
    """The tables, each with a condition, whose rows add up to what the edits add: those since the last fold and, when
    there is one, the fold."""
    done = applied.progress
    after = [seq for seq in done.failed if done.folded < seq <= done.seq]
    params |= {"version": applied.version_id, "folded": done.folded, "seq": done.seq, "failed": after}
    of_version = "plan_version_id = {version:UUID} AND "
    later = "seq > {folded:UInt32} AND seq <= {seq:UInt32} AND seq NOT IN {failed:Array(UInt32)}"
    parts = [("plan_edits_all", of_version + later)]
    if done.folded:
        parts.append(("plan_folds_all", of_version + "seq = {folded:UInt32}"))
    return parts


def compiled(
    query: GridQuery, run: Run, versions: Mapping[Hierarchy, UUID], after: str | None, limit: int, shown: Columns
) -> tuple[str, dict[str, Value]]:
    """The query and its parameters. Rows come by code, those under no node last; `after` is the last code of the page
    before. The sums are cut to the periods shown, and not the array of each series: that took longer than the sums."""
    values = (
        "countIf(first_lag = 1) AS series, arraySlice(sumForEach(forecast), {first:UInt32}, {length:UInt32}) AS total"
    )
    sql, params = _by_row(values, run.forecast_table, query, run, versions, after, limit)
    return sql, params | {"first": shown.skipped + 1, "length": shown.length}


def _by_row(
    values: str,
    table: str | Applied,
    query: GridQuery,
    run: Run,
    versions: Mapping[Hierarchy, UUID],
    after: str | None,
    limit: int,
    joins: str = "",
) -> tuple[str, dict[str, Value]]:
    """`values` of a table of the run with a row per series, or of the plan version's edits, by the rows of the query:
    the same rows whatever the table. For a page of SKUs of a run ordered by code, the forecast is grouped in that order
    and read up to the last SKU of the page. The other tables are read for the SKUs of the page only, which are chosen
    first. `joins` are those that `values` needs."""
    params: dict[str, Value] = {"limit": limit}
    member = MEMBER[query.shown.hierarchy]
    code, joined = member, ""
    if query.shown.level > 1:
        code = "node"
        # A member the version does not have joins nothing, and its node is the empty string.
        joined = (
            " ANY LEFT JOIN (SELECT member_code, nodes[{shown_level:UInt8}] AS node FROM hierarchy_members "  # noqa: S608 - a constant
            "WHERE hierarchy_version_id = {shown_version:UUID}) AS members ON members.member_code = " + member
        )
        params |= {"shown_level": query.shown.level - 1, "shown_version": versions[query.shown.hierarchy]}
    page_of_skus = run.by_code and query.shown == Level(Hierarchy.PRODUCT, 1) and after != OUTSIDE
    where = _wanted(query, versions, params)
    if page_of_skus and after is not None:
        where.append("item_code > {after:String}")  # a range of the table's order, which the pair below is not
        params["after"], after = after, None
    of_run = "run_id = {run:UUID}"
    if page_of_skus and table != run.forecast_table:
        params["run"] = run.id
        where.append(
            f"item_code IN (SELECT item_code FROM {run.forecast_table} WHERE {' AND '.join((of_run, *where))} "  # noqa: S608 - fixed pieces
            f"GROUP BY item_code ORDER BY item_code LIMIT {{limit:UInt32}})"
        )
    if isinstance(table, str):
        source = table
        params["run"] = run.id
        where.insert(0, of_run)
    else:  # the conditions inside, so that each table reads only what passes them
        parts = [
            f"SELECT {COLUMNS}, added FROM {name} WHERE {' AND '.join((of, *where))}"  # noqa: S608 - fixed pieces
            for name, of in added_parts(table, params)
        ]
        source, where = f"({' UNION ALL '.join(parts)}) AS edits", []
    if after is not None:
        where.append(f"({code} = '', {code}) > ({{after_last:UInt8}}, {{after:String}})")
        params |= {"after_last": int(after == OUTSIDE), "after": after}
    order, settings = "code = '', code", ""
    if page_of_skus:
        # Both the sums and the choice of the SKUs stop once they have the page: later when a filter leaves few series.
        # ClickHouse takes the setting from the end of the query only: inside the choice it does nothing.
        settings = " SETTINGS optimize_aggregation_in_order = 1"
        if table == run.forecast_table:
            order = "code"  # every series has an item
    sql = (
        f"SELECT {code} AS code, {values} "  # noqa: S608 - fixed pieces
        f"FROM {source}{joined}{joins} {'WHERE ' if where else ''}{' AND '.join(where)} "
        f"GROUP BY code ORDER BY {order} LIMIT {{limit:UInt32}}{settings}"
    )
    return sql, params


def _wanted(query: GridQuery, versions: Mapping[Hierarchy, UUID], params: dict[str, Value]) -> list[str]:
    """What a series has to pass to be in the query."""
    where = []
    if query.demand_type is not None:
        where.append("demand_type = {demand_type:String}")
        params["demand_type"] = query.demand_type.value
    where += [condition(one, versions, f"c{place}", params) for place, one in enumerate(query.conditions)]
    return where + own_part(versions, params)


def condition(one: Filter, versions: Mapping[Hierarchy, UUID], name: str, params: dict[str, Value]) -> str:
    member = MEMBER[one.at.hierarchy]
    if one.at.level == 1:
        params[name] = one.codes
        return f"{member} IN {{{name}:Array(String)}}"
    params[f"{name}_version"] = versions[one.at.hierarchy]
    # Its row policy keeps the reader to its tenant; a metric query names the tenant at every table besides (07 §2.2).
    own = "tenant_id = {tenant:UUID} AND " if "tenant" in params else ""
    known = f"SELECT member_code FROM hierarchy_members WHERE {own}hierarchy_version_id = {{{name}_version:UUID}}"  # noqa: S608
    if one.codes == (OUTSIDE,):
        return f"{member} NOT IN ({known})"
    params |= {name: one.codes, f"{name}_level": one.at.level - 1}
    return f"{member} IN ({known} AND nodes[{{{name}_level:UInt8}}] IN {{{name}:Array(String)}})"


async def read_rows(
    serving: Serving,
    context: TenantContext,
    query: GridQuery,
    run: Run,
    versions: Mapping[Hierarchy, UUID],
    after: str | None,
    limit: int,
    shown: Columns,
) -> list[Summed]:
    sql, params = compiled(query, run, versions, after, limit, shown)
    return [
        Summed(str(row["code"]), int(str(row["series"])), _floats(row["total"]))
        for row in await query_serving(serving, context, sql, params)
    ]


async def read_added(
    serving: Serving,
    context: TenantContext,
    query: GridQuery,
    run: Run,
    versions: Mapping[Hierarchy, UUID],
    after: str | None,
    limit: int,
    shown: Columns,
    applied: Applied,
) -> dict[str, list[float]]:
    """What the edits add to the rows that `read_rows` answers to the same arguments, by code; none for a row without
    edits. Their codes are some of those of the rows, in the same order, so the first `limit` hold all of the page's."""
    if not applied.progress.seq:
        return {}
    values = "arraySlice(sumForEach(added), {first:UInt32}, {length:UInt32}) AS total"
    sql, params = _by_row(values, applied, query, run, versions, after, limit)
    params |= {"first": shown.skipped + 1, "length": shown.length}
    return {str(row["code"]): _floats(row["total"]) for row in await query_serving(serving, context, sql, params)}


async def read_locked(
    serving: Serving,
    context: TenantContext,
    query: GridQuery,
    run: Run,
    versions: Mapping[Hierarchy, UUID],
    after: str | None,
    limit: int,
    shown: Columns,
    held: Held,
) -> list[Locked]:
    """How many series of the rows that `read_rows` answers to the same arguments are locked, by column. `held` has the
    locks by the forecast's own periods, those shown."""
    lengths = [len(places) for places in shown.parts]
    locks: dict[str, Value] = {
        "held": held.at,
        "column_lengths": lengths,
        "column_starts": [1 + sum(lengths[:place]) for place in range(len(lengths))],
    }
    joins, covers = covering(held.locks, versions, locks)
    periods = "arrayMap(locks -> bitAnd(covered, locks) != 0, {held:Array(UInt256)})"
    locked = f"arrayMap((start, length) -> arraySum(arraySlice({periods}, start, length)), {{column_starts:Array(UInt32)}}, {{column_lengths:Array(UInt32)}})"  # noqa: E501
    counted = f"if(first_lag != 1 OR ({covers} AS covered) = 0, [], {locked}) AS locked_periods"
    values = (
        f"sumForEach(arrayMap((found, length) -> toUInt64(found = length), {counted}, "
        "arrayResize({column_lengths:Array(UInt32)}, length(locked_periods)))) AS whole, "
        "sumForEach(arrayMap(found -> toUInt64(found > 0), locked_periods)) AS some"
    )
    sql, params = _by_row(values, run.forecast_table, query, run, versions, after, limit, joins)
    found = []
    for row in await query_serving(serving, context, sql, params | locks):
        whole, some = _counts(row["whole"]), _counts(row["some"])
        if any(some):
            partly = tuple(one - other for one, other in zip(some, whole, strict=True))
            found.append(Locked(str(row["code"]), tuple(whole), partly))
    return found


async def read_covering(
    serving: Serving,
    context: TenantContext,
    query: GridQuery,
    run: Run,
    versions: Mapping[Hierarchy, UUID],
    locks: Locks,
) -> int:
    """Which of the locks cover any series of the query's conditions, as a number with a bit for each."""
    params: dict[str, Value] = {"run": run.id}
    joins, covers = covering(locks, versions, params)
    where = ["run_id = {run:UUID}", "first_lag = 1", *_wanted(query, versions, params)]
    sql = (
        f"SELECT toString(groupBitOr({covers})) AS covered FROM {run.forecast_table}{joins} WHERE {' AND '.join(where)}"  # noqa: E501, S608 - fixed pieces
    )
    (row,) = await query_serving(serving, context, sql, params)
    return int(str(row["covered"]))


async def read_errors(
    serving: Serving,
    context: TenantContext,
    query: GridQuery,
    run: Run,
    versions: Mapping[Hierarchy, UUID],
    after: str | None,
    limit: int,
) -> list[Missed]:
    """The errors of the rows that `read_rows` answers to the same arguments. None for a run that has none."""
    values = (
        "countIf(arrayExists(one -> isNotNull(one), errors)) AS measured, "
        "toString(any(series_id)) AS one_series, sumForEach(errors) AS sums"
    )
    sql, params = _by_row(values, "forecast_errors_all", query, run, versions, after, limit)
    return [
        Missed(str(row["code"]), int(str(row["measured"])), str(row["one_series"]), _sums(row["sums"]))
        for row in await query_serving(serving, context, sql, params)
    ]


async def read_own_ranges(
    serving: Serving,
    context: TenantContext,
    run_id: UUID,
    versions: Mapping[Hierarchy, UUID],
    series: Sequence[str],
    shown: Columns,
    levels: Bounds,
) -> dict[str, list[Bounds]]:
    """The calibrated quantiles of single series at the two `levels`, by the periods shown; none for a series without
    them."""
    params: dict[str, Value] = {
        "run": run_id,
        "series": [int(one) for one in series],
        "skipped": shown.skipped,
        "last": shown.skipped + shown.length,
    }
    own = "".join(f" AND {one}" for one in own_part(versions, params))
    rows = await query_serving(
        serving,
        context,
        "SELECT toString(series_id) AS series, any(quantile_levels) AS levels, "  # noqa: S608 - fixed pieces
        "arrayMap(one -> one.2, arraySort(groupArray((lag, quantiles)))) AS spread FROM forecast "
        "WHERE run_id = {run:UUID} AND series_id IN {series:Array(UInt64)} "
        f"AND lag > {{skipped:UInt32}} AND lag <= {{last:UInt32}}{own} GROUP BY series_id",
        params,
    )
    found: dict[str, list[Bounds]] = {}
    for row in rows:
        known = _floats(row["levels"])
        if isinstance(row["spread"], list) and all(level in known for level in levels):
            low, high = (known.index(level) for level in levels)
            spread = [_floats(one) for one in row["spread"]]
            found[str(row["series"])] = [(one[low], one[high]) for one in spread]
    return found


def _sums(value: object) -> list[float | None]:
    if not isinstance(value, list):
        raise TypeError("expected an array")
    return [None if one is None else float(one) for one in value]


def _counts(value: object) -> list[int]:
    if not isinstance(value, list):
        raise TypeError("expected an array")
    return [int(one) for one in value]


def _floats(value: object) -> list[float]:
    if not isinstance(value, list):
        raise TypeError("expected an array")
    return [float(one) for one in value]
