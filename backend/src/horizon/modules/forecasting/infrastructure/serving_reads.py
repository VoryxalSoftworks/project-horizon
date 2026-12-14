"""Reads of a run's projections in ClickHouse for the forecast review (#102). Every query is fixed: values travel
as parameters, and the tenant's reader sees its own rows only (horizon.core.clickhouse.Serving)."""

from __future__ import annotations

from datetime import date
from uuid import UUID

from horizon.core.clickhouse import Row, Serving, Value
from horizon.core.tenancy import TenantContext
from horizon.modules.forecasting.domain.review import ForecastPoint, SeriesKeys

_KEY_COLUMNS = ("item_code", "location_code", "customer_code", "channel_code", "demand_type")
# Aliases differ from the columns: the search's WHERE must read the columns, not the aggregates.
_KEYS = ", ".join(f"any({column}) AS any_{column}" for column in _KEY_COLUMNS)
_SEARCH = (
    " AND (positionCaseInsensitive(item_code, {search:String}) > 0"
    " OR positionCaseInsensitive(location_code, {search:String}) > 0"
    " OR positionCaseInsensitive(customer_code, {search:String}) > 0"
    " OR positionCaseInsensitive(channel_code, {search:String}) > 0)"
)

_SERIES_HEAD = (
    f"SELECT series_id, {_KEYS} FROM forecast "  # noqa: S608 - module constants only
    "WHERE run_id = {run:UUID} AND series_id > {after:UInt64}"
)
_SERIES_TAIL = " GROUP BY series_id ORDER BY series_id LIMIT {limit:UInt32}"
_SERIES = _SERIES_HEAD + _SERIES_TAIL
_SERIES_SEARCHED = _SERIES_HEAD + _SEARCH + _SERIES_TAIL


async def list_series(
    serving: Serving, context: TenantContext, run_id: UUID, after: int, limit: int, search: str | None
) -> list[SeriesKeys]:
    """Up to `limit` series of the run after `after`, by `series_id` (the table's order after the run)."""
    sql = _SERIES_SEARCHED if search else _SERIES
    params: dict[str, Value] = {"run": run_id, "after": after, "limit": limit}
    if search:
        params["search"] = search
    rows = await serving.query(context, sql, params)
    return [_keys({"series_id": row["series_id"]} | {c: row[f"any_{c}"] for c in _KEY_COLUMNS}) for row in rows]


async def series_forecast(
    serving: Serving, context: TenantContext, run_id: UUID, series_id: int
) -> tuple[SeriesKeys | None, list[ForecastPoint]]:
    rows = await serving.query(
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
    """The recorded quantity of each period of the series in the snapshot, from `first` to before `before`."""
    rows = await serving.query(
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
