"""Reads of a run's projections in ClickHouse for the forecast review (#102). Every query is fixed: values travel
as parameters, and the tenant's reader sees its own rows only (horizon.core.clickhouse.Serving)."""

from __future__ import annotations

from datetime import date
from uuid import UUID

from horizon.core.clickhouse import RETRYABLE, ClickHouseError, Row, Serving, Value
from horizon.core.http.errors import ServingBusy
from horizon.core.tenancy import TenantContext
from horizon.modules.forecasting.domain.review import ForecastPoint, SeriesKeys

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
    rows = await _query(serving, context, sql, params)
    return [_keys(row) for row in rows]


async def series_forecast(
    serving: Serving, context: TenantContext, run_id: UUID, series_id: int
) -> tuple[SeriesKeys | None, list[ForecastPoint]]:
    rows = await _query(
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
    rows = await _query(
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


async def _query(serving: Serving, context: TenantContext, sql: str, params: dict[str, Value]) -> list[Row]:
    """`serving.query`, with the refusals a later attempt may not get answered as `ServingBusy` (503)."""
    try:
        return await serving.query(context, sql, params)
    except ClickHouseError as error:
        if error.code in RETRYABLE:
            raise ServingBusy("the serving store did not answer; try again") from error
        raise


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
