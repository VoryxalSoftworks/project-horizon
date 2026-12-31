"""Reads of a run's inventory policies next to the newest stock balances, in ClickHouse (#489). Every query is fixed:
values travel as parameters, and the tenant's reader sees its own rows only (horizon.core.clickhouse.Serving).

A query reads at most one row per item-location of the run and one of the balances. Both tables are in the order of the
join, so ClickHouse merges them (`full_sorting_merge`) instead of holding one of them in memory: at 2,000,000
item-locations a query takes about 200 MB of the server's memory. Many at once can still need more than the server has:
that is `ServingBusy`, to be asked again, and not an error of the query.
"""

from __future__ import annotations

import io
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, cast
from uuid import UUID

import pyarrow as pa
import pyarrow.parquet as pq

from horizon.core.canonical.contracts import Bucket
from horizon.core.clickhouse import ClickHouseError, Row, Serving, Value
from horizon.core.http.errors import ServingBusy
from horizon.core.http.serving import query_serving
from horizon.core.tenancy import TenantContext
from horizon.modules.forecasting.domain.inventory_health import (
    NOT_IN_RUN,
    Balances,
    HealthFilter,
    HealthGroup,
    HealthGroupKey,
    ItemLocationHealth,
    StockState,
)

_MEMORY_LIMIT = 241
_SETTINGS = " SETTINGS join_algorithm = 'full_sorting_merge'"
_RANKS = {state: rank for rank, state in enumerate(StockState)}  # the order of a list of several states

# A run without locations has one row per item: the stock of all its locations. Rounded, since a sum of floats may
# depend on the order of its rows and the pages of a list may not.
_AMOUNTS = ("on_hand", "in_transit", "on_order", "allocated", "blocked")
_BALANCES = (
    "SELECT item_code, location_code, 1 AS held, on_hand, in_transit, on_order, allocated, blocked "
    "FROM inventory_balances"
)
_BALANCES_OF_ITEMS = (
    "SELECT item_code, '' AS location_code, 1 AS held, "  # noqa: S608 - constants
    + ", ".join(f"round(sum(b.{name}), 6) AS {name}" for name in _AMOUNTS)
    + " FROM inventory_balances AS b"
)
_POLICIES = (
    "SELECT item_code, location_code, toString(demand_type) AS demand_type, toString(segment) AS segment, "
    "1 AS planned, lead_time_days, review_days, reorder_point, order_up_to, toString(uncomputed) AS uncomputed, "
    "if(lead_time_days + review_days > 0, expected_demand / (lead_time_days + review_days), NULL) AS daily_demand "
    "FROM inventory_policies WHERE run_id = {run:UUID}"
)
# Checked in this order (`StockState`).
_STATE = (
    "multiIf(held = 0, 'no_balance', order_up_to IS NULL OR reorder_point IS NULL, 'no_levels', "
    "available <= 0 AND daily_demand > 0, 'out_of_stock', position < reorder_point, 'at_risk', "
    "position > order_up_to, 'excess', 'healthy')"
)
_GAP = (
    "multiIf(state IN ('out_of_stock', 'at_risk'), greatest(reorder_point - position, 0), "
    "state = 'excess', position - order_up_to, NULL)"
)


@dataclass(frozen=True, slots=True)
class After:
    """The last row of a page: its place in the list."""

    rank: int
    off: str  # as ClickHouse writes the number, so that it reads the same one back
    item_code: str
    location_code: str
    demand_type: str


async def balances(serving: Serving, context: TenantContext, snapshot_id: UUID | None) -> Balances | None:
    """The balances of `snapshot_id`, or the newest: of the latest day, and of its latest version."""
    only = " WHERE snapshot_id = {snapshot:UUID}" if snapshot_id is not None else ""
    rows = await query_serving(
        serving,
        context,
        "SELECT snapshot_id, snapshot_date, bucket, toUnixTimestamp64Micro(created_at) AS created "  # noqa: S608
        f"FROM inventory_balance_snapshots{only} ORDER BY snapshot_date DESC, created_at DESC, snapshot_id LIMIT 1",
        {} if snapshot_id is None else {"snapshot": snapshot_id},
    )
    if not rows:
        return None
    (row,) = rows
    return Balances(
        UUID(str(row["snapshot_id"])),
        date.fromisoformat(str(row["snapshot_date"])),
        cast(Bucket, str(row["bucket"])),
        datetime.fromtimestamp(int(str(row["created"])) / 1_000_000, UTC),
    )


async def groups(
    serving: Serving,
    context: TenantContext,
    run_id: UUID,
    snapshot_id: UUID,
    by: HealthGroupKey,
    only: HealthFilter,
    after: tuple[int, str] | None,
    limit: int,
    *,
    locations: bool,
) -> tuple[HealthGroup, list[HealthGroup]]:
    """The total, and up to `limit` groups after `after` (how many are out of stock or at risk, code): those with the
    most of them first."""
    code = "segment" if by is HealthGroupKey.SEGMENT else "location_code"
    source, params = _source(run_id, snapshot_id, only, locations)
    counts = ", ".join(f"countIf(state = '{state.value}') AS {state.value}" for state in StockState)
    flagged = "countIf(state IN ('out_of_stock', 'at_risk'))"
    beyond = ""
    if after is not None:
        params |= {"flagged": after[0], "code": after[1]}
        beyond = (
            " HAVING whole = 1 OR flagged < {flagged:UInt64} OR (flagged = {flagged:UInt64} AND code > {code:String})"
        )
    rows = await _query(
        serving,
        context,
        f"SELECT {code} AS code, grouping({code}) AS whole, {counts}, {flagged} AS flagged, "  # noqa: S608 - constants
        f"quantileExactInclusive(0.5)(coverage_days) AS coverage FROM ({source}) "
        f"GROUP BY GROUPING SETS (({code}), ()){beyond} "
        "ORDER BY whole DESC, flagged DESC, code LIMIT {limit:UInt32}",
        params | {"limit": limit + 1},
    )
    found = [_group(row) for row in rows if not int(str(row["whole"]))]
    totals = [_group(row) for row in rows if int(str(row["whole"]))]
    return totals[0] if totals else HealthGroup(None, dict.fromkeys(StockState, 0), None), found


async def item_locations(
    serving: Serving,
    context: TenantContext,
    run_id: UUID,
    snapshot_id: UUID,
    only: HealthFilter,
    after: After | None,
    limit: int,
    *,
    locations: bool,
) -> list[tuple[ItemLocationHealth, After]]:
    """Up to `limit` item-locations after `after`, by state (`StockState`), then the days of demand they lack or have
    too much, the most first."""
    source, params = _source(run_id, snapshot_id, only, locations)
    where = []
    if only.state is not None:
        where.append("state = {state:String}")
        params["state"] = only.state.value
    if after is not None:
        where.append(
            "(rank > {rank:UInt8} OR (rank = {rank:UInt8} AND (off < {off:Float64} OR (off = {off:Float64} "
            "AND (item_code, location_code, demand_type) > ({item:String}, {location:String}, {type:String})))))"
        )
        params |= {"rank": after.rank, "off": after.off}
        params |= {"item": after.item_code, "location": after.location_code, "type": after.demand_type}
    sql = f"SELECT *, toString(off) AS off_text FROM ({source})"  # noqa: S608 - constants
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY rank, off DESC, item_code, location_code, demand_type LIMIT {limit:UInt32}"
    rows = await _query(serving, context, sql, params | {"limit": limit})
    return [(_item_location(row), _place(row)) for row in rows]


def _source(run_id: UUID, snapshot_id: UUID, only: HealthFilter, locations: bool) -> tuple[str, dict[str, Value]]:
    """Each item-location of the run or with stock, with its state. One that only the balances have counts when it has
    any stock: without demand to plan for, that is stock nobody expects to sell."""
    params: dict[str, Value] = {"run": run_id, "snapshot": snapshot_id}
    here = ""
    for name, value in (("item_code", only.item_code), ("location_code", only.location_code)):
        if value is not None:
            here += f" AND {name} = {{only_{name}:String}}"
            params[f"only_{name}"] = value
    policies = _POLICIES + here
    of_snapshot = " WHERE snapshot_id = {snapshot:UUID}"
    if locations:
        held = _BALANCES + of_snapshot + here
    else:  # filters by location never get here (application.inventory_health)
        held = _BALANCES_OF_ITEMS + of_snapshot + here + " GROUP BY item_code"
    joined = (
        "SELECT if(p.planned = 1, p.item_code, b.item_code) AS item_code, "  # noqa: S608 - constants
        "if(p.planned = 1, p.location_code, b.location_code) AS location_code, p.demand_type AS demand_type, "
        "p.segment AS segment, p.lead_time_days AS lead_time_days, "
        "if(p.planned = 1, p.review_days, NULL) AS review_days, "
        "p.reorder_point AS reorder_point, p.order_up_to AS order_up_to, p.daily_demand AS daily_demand, "
        f"if(p.planned = 1, p.uncomputed, '{NOT_IN_RUN}') AS uncomputed, b.held AS held, "
        "if(b.held = 1, b.on_hand, NULL) AS on_hand, b.in_transit AS in_transit, b.on_order AS on_order, "
        "b.allocated AS allocated, b.blocked AS blocked, "
        "b.on_hand - ifNull(b.allocated, 0) - ifNull(b.blocked, 0) AS available, "
        "available + ifNull(b.in_transit, 0) + ifNull(b.on_order, 0) AS position "
        f"FROM ({policies}) AS p FULL JOIN ({held}) AS b "
        "ON p.item_code = b.item_code AND p.location_code = b.location_code "
        "WHERE p.planned = 1 OR b.on_hand != 0 OR ifNull(b.in_transit, 0) != 0 "
        "OR ifNull(b.on_order, 0) != 0"
    )
    ranks = ", ".join(f"state = '{state.value}', {rank}" for state, rank in _RANKS.items())
    source = (
        f"SELECT *, {_STATE} AS state, multiIf({ranks}, 255) AS rank, "  # noqa: S608 - constants
        "if(held = 1 AND daily_demand > 0, available / daily_demand, NULL) AS coverage_days, "
        f"{_GAP} AS gap, if(daily_demand > 0, gap / daily_demand, NULL) AS gap_days, "
        "multiIf(gap IS NULL, 0, gap_days IS NULL, inf, assumeNotNull(gap_days)) AS off "
        f"FROM ({joined})"
    )
    if only.segment is not None:
        source = f"SELECT * FROM ({source}) WHERE segment = {{only_segment:String}}"  # noqa: S608 - constants
        params["only_segment"] = only.segment
    return source, params


async def levels_and_stock(
    serving: Serving, context: TenantContext, run_id: UUID, snapshot_id: UUID, first: str, last: str
) -> pa.Table:
    """The run's levels of the items from `first` to `last`, by item, location and demand type, each with its balance:
    `held` is 0 without one."""
    items = " AND item_code >= {first:String} AND item_code <= {last:String}"
    amounts = ", ".join(f"b.{name} AS {name}" for name in _AMOUNTS)
    sql = (
        "SELECT p.item_code AS item_code, p.location_code AS location_code, "  # noqa: S608 - constants
        "toString(p.demand_type) AS demand_type, p.lead_time_days AS lead_time_days, p.review_days AS review_days, "
        "p.expected_demand AS expected_demand, p.safety_stock AS safety_stock, p.order_up_to AS order_up_to, "
        f"toString(p.uncomputed) AS uncomputed, b.held AS held, {amounts} "
        f"FROM (SELECT * FROM inventory_policies WHERE run_id = {{run:UUID}}{items}) AS p "
        f"LEFT JOIN ({_BALANCES} WHERE snapshot_id = {{snapshot:UUID}}{items}) AS b "
        "ON p.item_code = b.item_code AND p.location_code = b.location_code "
        "ORDER BY item_code, location_code, demand_type" + _SETTINGS
    )
    params: dict[str, Value] = {"run": run_id, "snapshot": snapshot_id, "first": first, "last": last}
    body = await serving.clickhouse.parquet(await serving.identities.reader(context.tenant_id), sql, params)
    return pq.read_table(io.BytesIO(body))


async def balances_outside_run(
    serving: Serving, context: TenantContext, run_id: UUID, snapshot_id: UUID, first: str, last: str
) -> pa.Table:
    """The balances of the items from `first` to `last` at the locations where the run has no levels of them, such as a
    centre that sells nothing itself."""
    items = " AND item_code >= {first:String} AND item_code <= {last:String}"
    amounts = ", ".join(f"b.{name} AS {name}" for name in _AMOUNTS)
    sql = (
        f"SELECT b.item_code AS item_code, b.location_code AS location_code, b.held AS held, {amounts} "  # noqa: S608
        f"FROM ({_BALANCES} WHERE snapshot_id = {{snapshot:UUID}}{items}) AS b "
        "LEFT JOIN (SELECT DISTINCT item_code, location_code, 1 AS planned FROM inventory_policies "
        f"WHERE run_id = {{run:UUID}}{items}) AS p "
        "ON b.item_code = p.item_code AND b.location_code = p.location_code WHERE p.planned = 0" + _SETTINGS
    )
    params: dict[str, Value] = {"run": run_id, "snapshot": snapshot_id, "first": first, "last": last}
    body = await serving.clickhouse.parquet(await serving.identities.reader(context.tenant_id), sql, params)
    return pq.read_table(io.BytesIO(body))


async def _query(serving: Serving, context: TenantContext, sql: str, params: Mapping[str, Value]) -> list[Row]:
    try:
        return await query_serving(serving, context, sql + _SETTINGS, params)
    except ClickHouseError as error:
        if error.code == _MEMORY_LIMIT:
            raise ServingBusy("the serving store is short of memory; try again") from error
        raise


def _group(row: Row) -> HealthGroup:
    states = {state: int(str(row[state.value])) for state in StockState}
    return HealthGroup(str(row["code"]) or None, states, _number(row["coverage"]))


def _item_location(row: Row) -> ItemLocationHealth:
    held = bool(int(str(row["held"])))
    numbers = ("daily_demand", "coverage_days", "lead_time_days", "review_days", "reorder_point", "order_up_to")
    values: dict[str, Any] = {name: _number(row[name]) for name in (*numbers, *_AMOUNTS, "gap", "gap_days")}
    values |= {name: _number(row[name]) if held else None for name in ("available", "position")}
    return ItemLocationHealth(
        item_code=str(row["item_code"]),
        location_code=str(row["location_code"]) or None,
        demand_type=str(row["demand_type"]) or None,
        segment=str(row["segment"]) or None,
        state=StockState(str(row["state"])),
        uncomputed=None if row["uncomputed"] is None else str(row["uncomputed"]),
        **values,
    )


def _place(row: Row) -> After:
    keys = (str(row[name]) for name in ("item_code", "location_code", "demand_type"))
    return After(int(str(row["rank"])), str(row["off_text"]), *keys)


def _number(value: object) -> float | None:
    return None if value is None else float(str(value))
