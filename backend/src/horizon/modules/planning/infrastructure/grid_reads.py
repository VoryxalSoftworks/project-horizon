"""The grid's query in ClickHouse (issue #414, 02-data-platform §4.3). The SQL is put together from the fixed pieces
below; codes, ids and the page travel as parameters, and the tenant's reader sees its own rows only.

It reads one row per series of the run, whatever the level, and the members of the hierarchies it needs."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from uuid import UUID

from horizon.core.clickhouse import Serving, Value
from horizon.core.http.serving import query_serving
from horizon.core.tenancy import TenantContext
from horizon.modules.planning.domain.grid import OUTSIDE, Columns, Filter, GridQuery, Hierarchy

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


def compiled(
    query: GridQuery, run_id: UUID, versions: Mapping[Hierarchy, UUID], after: str | None, limit: int, shown: Columns
) -> tuple[str, dict[str, Value]]:
    """The query and its parameters. Rows come by code, those under no node last; `after` is the last code of the page
    before."""
    params: dict[str, Value] = {"run": run_id, "limit": limit, "first": shown.skipped + 1, "length": shown.length}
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
    where = ["run_id = {run:UUID}"]
    for place, condition in enumerate(query.conditions):
        where.append(_condition(condition, versions, f"c{place}", params))
    if after is not None:
        where.append(f"({code} = '', {code}) > ({{after_last:UInt8}}, {{after:String}})")
        params |= {"after_last": int(after == OUTSIDE), "after": after}
    sql = (
        f"SELECT {code} AS code, countIf(first_lag = 1) AS series, "  # noqa: S608 - fixed pieces
        "sumForEach(arraySlice(forecast, {first:UInt32}, {length:UInt32})) AS total "
        f"FROM forecast_series{joined} WHERE {' AND '.join(where)} "
        "GROUP BY code ORDER BY code = '', code LIMIT {limit:UInt32}"
    )
    return sql, params


def _condition(one: Filter, versions: Mapping[Hierarchy, UUID], name: str, params: dict[str, Value]) -> str:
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


def _floats(value: object) -> list[float]:
    if not isinstance(value, list):
        raise TypeError("expected an array")
    return [float(one) for one in value]
