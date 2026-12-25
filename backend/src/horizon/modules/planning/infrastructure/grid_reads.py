"""The grid's query in ClickHouse (issue #414, 02-data-platform §4.3). The SQL is put together from the fixed pieces
below; codes, ids and the page travel as parameters, and the tenant's reader sees its own rows only.

It reads one row per series of the run, whatever the level, and the members of the hierarchies it needs. The errors
that the ranges of the rows come from (issue #418) have a row per series too, in `forecast_errors`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from uuid import UUID

from horizon.core.clickhouse import Serving, Value
from horizon.core.http.serving import query_serving
from horizon.core.tenancy import TenantContext
from horizon.modules.planning.domain.edits import Progress
from horizon.modules.planning.domain.grid import OUTSIDE, Columns, Filter, GridQuery, Hierarchy

type Bounds = tuple[float, float]  # the low one and the high one

_MEMBER = {
    Hierarchy.PRODUCT: "item_code",
    Hierarchy.LOCATION: "location_code",
    Hierarchy.CUSTOMER: "customer_code",
    Hierarchy.CHANNEL: "channel_code",
}


@dataclass(frozen=True, slots=True)
class Summed:
    code: str
    series: int
    values: list[float]  # by the forecast's own periods, those shown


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


def compiled(
    query: GridQuery, run_id: UUID, versions: Mapping[Hierarchy, UUID], after: str | None, limit: int, shown: Columns
) -> tuple[str, dict[str, Value]]:
    """The query and its parameters. Rows come by code, those under no node last; `after` is the last code of the page
    before."""
    values = (
        "countIf(first_lag = 1) AS series, sumForEach(arraySlice(forecast, {first:UInt32}, {length:UInt32})) AS total"
    )
    sql, params = _by_row(values, "forecast_series", query, run_id, versions, after, limit)
    return sql, params | {"first": shown.skipped + 1, "length": shown.length}


def _by_row(
    values: str,
    table: str,
    query: GridQuery,
    run_id: UUID,
    versions: Mapping[Hierarchy, UUID],
    after: str | None,
    limit: int,
    applied: Applied | None = None,
) -> tuple[str, dict[str, Value]]:
    """`values` of a table with a row per series, by the rows of the query: the same rows whatever the table. The table
    is of the run or, with `applied`, of the plan version's edits."""
    params: dict[str, Value] = {"limit": limit}
    member = _MEMBER[query.shown.hierarchy]
    code, joined = member, ""
    if query.shown.level > 1:
        code = "node"
        # A member the version does not have joins nothing, and its node is the empty string.
        joined = (
            " ANY LEFT JOIN (SELECT member_code, nodes[{shown_level:UInt8}] AS node FROM hierarchy_members "  # noqa: S608 - a constant
            "WHERE hierarchy_version_id = {shown_version:UUID}) AS members ON members.member_code = " + member
        )
        params |= {"shown_level": query.shown.level - 1, "shown_version": versions[query.shown.hierarchy]}
    if applied is None:
        where = ["run_id = {run:UUID}"]
        params["run"] = run_id
    else:
        where = ["plan_version_id = {version:UUID}", "seq <= {seq:UInt32}", "seq NOT IN {failed:Array(UInt32)}"]
        progress = applied.progress
        params |= {"version": applied.version_id, "seq": progress.seq, "failed": list(progress.failed)}
    if query.demand_type is not None:
        where.append("demand_type = {demand_type:String}")
        params["demand_type"] = query.demand_type.value
    for place, one in enumerate(query.conditions):
        where.append(condition(one, versions, f"c{place}", params))
    if after is not None:
        where.append(f"({code} = '', {code}) > ({{after_last:UInt8}}, {{after:String}})")
        params |= {"after_last": int(after == OUTSIDE), "after": after}
    sql = (
        f"SELECT {code} AS code, {values} "  # noqa: S608 - fixed pieces
        f"FROM {table}{joined} WHERE {' AND '.join(where)} "
        "GROUP BY code ORDER BY code = '', code LIMIT {limit:UInt32}"
    )
    return sql, params


def condition(one: Filter, versions: Mapping[Hierarchy, UUID], name: str, params: dict[str, Value]) -> str:
    member = _MEMBER[one.at.hierarchy]
    if one.at.level == 1:
        params[name] = one.codes
        return f"{member} IN {{{name}:Array(String)}}"
    params[f"{name}_version"] = versions[one.at.hierarchy]
    known = f"SELECT member_code FROM hierarchy_members WHERE hierarchy_version_id = {{{name}_version:UUID}}"  # noqa: S608
    if one.codes == (OUTSIDE,):
        return f"{member} NOT IN ({known})"
    params |= {name: one.codes, f"{name}_level": one.at.level - 1}
    return f"{member} IN ({known} AND nodes[{{{name}_level:UInt8}}] IN {{{name}:Array(String)}})"


async def read_rows(
    serving: Serving,
    context: TenantContext,
    query: GridQuery,
    run_id: UUID,
    versions: Mapping[Hierarchy, UUID],
    after: str | None,
    limit: int,
    shown: Columns,
) -> list[Summed]:
    sql, params = compiled(query, run_id, versions, after, limit, shown)
    return [
        Summed(str(row["code"]), int(str(row["series"])), _floats(row["total"]))
        for row in await query_serving(serving, context, sql, params)
    ]


async def read_added(
    serving: Serving,
    context: TenantContext,
    query: GridQuery,
    run_id: UUID,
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
    values = "sumForEach(arraySlice(added, {first:UInt32}, {length:UInt32})) AS total"
    sql, params = _by_row(values, "plan_edits", query, run_id, versions, after, limit, applied)
    params |= {"first": shown.skipped + 1, "length": shown.length}
    return {str(row["code"]): _floats(row["total"]) for row in await query_serving(serving, context, sql, params)}


async def read_errors(
    serving: Serving,
    context: TenantContext,
    query: GridQuery,
    run_id: UUID,
    versions: Mapping[Hierarchy, UUID],
    after: str | None,
    limit: int,
) -> list[Missed]:
    """The errors of the rows that `read_rows` answers to the same arguments. None for a run that has none."""
    values = (
        "countIf(arrayExists(one -> isNotNull(one), errors)) AS measured, "
        "toString(any(series_id)) AS one_series, sumForEach(errors) AS sums"
    )
    sql, params = _by_row(values, "forecast_errors", query, run_id, versions, after, limit)
    return [
        Missed(str(row["code"]), int(str(row["measured"])), str(row["one_series"]), _sums(row["sums"]))
        for row in await query_serving(serving, context, sql, params)
    ]


async def read_own_ranges(
    serving: Serving, context: TenantContext, run_id: UUID, series: Sequence[str], shown: Columns, levels: Bounds
) -> dict[str, list[Bounds]]:
    """The calibrated quantiles of single series at the two `levels`, by the periods shown; none for a series without
    them."""
    rows = await query_serving(
        serving,
        context,
        "SELECT toString(series_id) AS series, any(quantile_levels) AS levels, "
        "arrayMap(one -> one.2, arraySort(groupArray((lag, quantiles)))) AS spread FROM forecast "
        "WHERE run_id = {run:UUID} AND series_id IN {series:Array(UInt64)} "
        "AND lag > {skipped:UInt32} AND lag <= {last:UInt32} GROUP BY series_id",
        {
            "run": run_id,
            "series": [int(one) for one in series],
            "skipped": shown.skipped,
            "last": shown.skipped + shown.length,
        },
    )
    found: dict[str, list[Bounds]] = {}
    for row in rows:
        own = _floats(row["levels"])
        if isinstance(row["spread"], list) and all(level in own for level in levels):
            low, high = (own.index(level) for level in levels)
            spread = [_floats(one) for one in row["spread"]]
            found[str(row["series"])] = [(one[low], one[high]) for one in spread]
    return found


def _sums(value: object) -> list[float | None]:
    if not isinstance(value, list):
        raise TypeError("expected an array")
    return [None if one is None else float(one) for one in value]


def _floats(value: object) -> list[float]:
    if not isinstance(value, list):
        raise TypeError("expected an array")
    return [float(one) for one in value]
