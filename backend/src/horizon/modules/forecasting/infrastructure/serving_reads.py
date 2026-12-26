"""Reads of a run's projections in ClickHouse for the forecast review (#102). Every query is fixed: values travel
as parameters, and the tenant's reader sees its own rows only (horizon.core.clickhouse.Serving)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID

from horizon.core.clickhouse import Row, Serving, Value
from horizon.core.http.serving import query_serving
from horizon.core.tenancy import TenantContext
from horizon.modules.forecasting.domain.ranges import GroupKey
from horizon.modules.forecasting.domain.review import ForecastPoint, SeriesKeys
from horizon.modules.forecasting.domain.run_policies import POLICY_KEYS, POLICY_VALUES, RunPolicy

_SEARCH = (
    " AND (positionCaseInsensitiveUTF8(item_code, {search:String}) > 0"
    " OR positionCaseInsensitiveUTF8(location_code, {search:String}) > 0"
    " OR positionCaseInsensitiveUTF8(customer_code, {search:String}) > 0"
    " OR positionCaseInsensitiveUTF8(channel_code, {search:String}) > 0)"
)

# Every series has one row at lag 1, so the list reads one row per series in the table's order (tenant, run,
# series_id, period) and stops at the page's end: no aggregation over the run's other rows.
_SERIES_HEAD = (
    "SELECT series_id, item_code, location_code, customer_code, channel_code, demand_type FROM forecast "
    "WHERE run_id = {run:UUID} AND lag = 1 AND series_id >= {start:UInt64}"
)
_SERIES_TAIL = " ORDER BY series_id LIMIT {limit:UInt32}"
_SERIES = _SERIES_HEAD + _SERIES_TAIL
_SERIES_SEARCHED = _SERIES_HEAD + _SEARCH + _SERIES_TAIL


async def list_series(
    serving: Serving, context: TenantContext, run_id: UUID, start: int, limit: int, search: str | None
) -> list[SeriesKeys]:
    """Up to `limit` series of the run from `start` on, by `series_id` (the table's order after the run)."""
    sql = _SERIES_SEARCHED if search else _SERIES
    params: dict[str, Value] = {"run": run_id, "start": start, "limit": limit}
    if search:
        params["search"] = search
    rows = await query_serving(serving, context, sql, params)
    return [_keys(row) for row in rows]


async def series_forecast(
    serving: Serving, context: TenantContext, run_id: UUID, series_id: int
) -> tuple[SeriesKeys | None, list[ForecastPoint]]:
    rows = await query_serving(
        serving,
        context,
        "SELECT series_id, item_code, location_code, customer_code, channel_code, demand_type, period_start, lag, "
        "model, forecast, quantile_levels, quantiles FROM forecast "
        "WHERE run_id = {run:UUID} AND series_id = {series:UInt64} ORDER BY period_start",
        {"run": run_id, "series": series_id},
    )
    if not rows:
        return None, []
    points = [
        ForecastPoint(
            period_start=date.fromisoformat(str(row["period_start"])),
            lag=int(str(row["lag"])),
            model=str(row["model"]),
            forecast=float(str(row["forecast"])),
            quantiles=tuple(sorted(zip(_floats(row["quantile_levels"]), _floats(row["quantiles"]), strict=True))),
        )
        for row in rows
    ]
    return _keys(rows[0]), points


async def series_history(
    serving: Serving, context: TenantContext, snapshot_id: UUID, series_id: int, first: date, before: date
) -> dict[date, float | None]:
    """The recorded quantity of each period of the series in the snapshot, from `first` to before `before`. A
    snapshot's files cover distinct periods of a series, so the sum adds no period twice."""
    rows = await query_serving(
        serving,
        context,
        "SELECT period_start, sum(quantity) AS quantity FROM demand_history "
        "WHERE source IN (SELECT source FROM snapshot_files WHERE snapshot_id = {snapshot:UUID}) "
        "AND series_id = {series:UInt64} AND period_start >= {first:Date} AND period_start < {before:Date} "
        "GROUP BY period_start",
        {"snapshot": snapshot_id, "series": series_id, "first": first, "before": before},
    )
    return {
        date.fromisoformat(str(row["period_start"])): None if row["quantity"] is None else float(str(row["quantity"]))
        for row in rows
    }


@dataclass(frozen=True, slots=True)
class GroupErrors:
    code: str
    demand_type: str
    series: int
    errors: list[float | None]  # None where none of the series was scored


@dataclass(frozen=True, slots=True)
class GroupForecast:
    period_start: date
    forecast: float
    levels: list[float]
    quantiles: list[float]  # of one of the group's series: the group's own when it has one series


async def group_errors(
    serving: Serving, context: TenantContext, run_id: UUID, by: GroupKey, after: tuple[str, str] | None, limit: int
) -> list[GroupErrors]:
    """Up to `limit` groups of the run's series after `after` (code, demand type), with the sums of their errors."""
    params: dict[str, Value] = {"run": run_id, "limit": limit}
    beyond = ""
    if after is not None:
        params |= {"code": after[0], "type": after[1]}
        beyond = f" AND ({_code(by)}, toString(demand_type)) > ({{code:String}}, {{type:String}})"
    rows = await query_serving(
        serving,
        context,
        f"SELECT {_code(by)} AS code, toString(demand_type) AS type, count() AS series, "  # noqa: S608 - constants
        "sumForEach(errors) AS sums FROM forecast_errors_all WHERE run_id = {run:UUID}"
        f"{beyond} GROUP BY code, type ORDER BY code, type LIMIT {{limit:UInt32}}",
        params,
    )
    return [
        GroupErrors(str(row["code"]), str(row["type"]), int(str(row["series"])), _sums(row["sums"])) for row in rows
    ]


async def group_forecasts(
    serving: Serving, context: TenantContext, run_id: UUID, by: GroupKey, first: tuple[str, str], last: tuple[str, str]
) -> dict[tuple[str, str], list[GroupForecast]]:
    """The forecast of each group from `first` to `last` (code, demand type), by period."""
    rows = await query_serving(
        serving,
        context,
        f"SELECT {_code(by)} AS code, toString(demand_type) AS type, period_start, "  # noqa: S608 - constants
        "sum(forecast) AS total, any(quantile_levels) AS levels, any(quantiles) AS spread FROM forecast "
        f"WHERE run_id = {{run:UUID}} AND ({_code(by)}, toString(demand_type)) >= ({{code:String}}, {{type:String}}) "
        f"AND ({_code(by)}, toString(demand_type)) <= ({{last_code:String}}, {{last_type:String}}) "
        "GROUP BY code, type, period_start ORDER BY code, type, period_start",
        {"run": run_id, "code": first[0], "type": first[1], "last_code": last[0], "last_type": last[1]},
    )
    found: dict[tuple[str, str], list[GroupForecast]] = {}
    for row in rows:
        found.setdefault((str(row["code"]), str(row["type"])), []).append(
            GroupForecast(
                date.fromisoformat(str(row["period_start"])),
                float(str(row["total"])),
                _floats(row["levels"]),
                _floats(row["spread"]),
            )
        )
    return found


_POLICY_KEY = "(item_code, location_code, toString(demand_type))"  # the table's order after the run


async def list_policies(
    serving: Serving,
    context: TenantContext,
    run_id: UUID,
    item_code: str | None,
    after: tuple[str, str, str] | None,
    limit: int,
) -> list[RunPolicy]:
    """Up to `limit` inventory policies of the run after `after` (`POLICY_KEYS`), of one item when it is given."""
    sql = f"SELECT {', '.join((*POLICY_KEYS, *POLICY_VALUES))} FROM inventory_policies WHERE run_id = {{run:UUID}}"  # noqa: S608 - constants
    params: dict[str, Value] = {"run": run_id, "limit": limit}
    if item_code is not None:
        sql += " AND item_code = {only:String}"
        params["only"] = item_code
    if after is not None:
        sql += " AND item_code >= {item:String}"  # for the primary index, which the next condition does not use
        sql += f" AND {_POLICY_KEY} > ({{item:String}}, {{location:String}}, {{type:String}})"
        params |= {"item": after[0], "location": after[1], "type": after[2]}
    sql += f" ORDER BY {_POLICY_KEY} LIMIT {{limit:UInt32}}"
    return [_policy(row) for row in await query_serving(serving, context, sql, params)]


async def has_policies(serving: Serving, context: TenantContext, run_id: UUID) -> bool:
    sql = "SELECT 1 AS found FROM inventory_policies WHERE run_id = {run:UUID} LIMIT 1"
    return bool(await query_serving(serving, context, sql, {"run": run_id}))


def _policy(row: Row) -> RunPolicy:
    keys: dict[str, Any] = {key: row[key] or None for key in POLICY_KEYS}
    return RunPolicy(**(keys | {name: row[name] for name in POLICY_VALUES} | {"item_code": row["item_code"]}))


def _sums(value: object) -> list[float | None]:
    if not isinstance(value, list):
        raise TypeError("expected an array")
    return [None if item is None else float(str(item)) for item in value]


def _code(by: GroupKey) -> str:
    return by.column or "''"


def _keys(row: Row) -> SeriesKeys:
    return SeriesKeys(
        series_id=int(str(row["series_id"])),  # UInt64 comes quoted
        item_code=str(row["item_code"]),
        location_code=str(row["location_code"]),
        customer_code=str(row["customer_code"]),
        channel_code=str(row["channel_code"]),
        demand_type=str(row["demand_type"]),
    )


def _floats(value: object) -> list[float]:
    if not isinstance(value, list):
        raise TypeError("expected an array")
    return [float(str(item)) for item in value]
