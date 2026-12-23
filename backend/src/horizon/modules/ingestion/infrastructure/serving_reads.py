"""Reads of demand history in ClickHouse (issue #393). Every query is fixed: values travel as parameters, and the
tenant's reader sees its own rows only (horizon.core.clickhouse.Serving)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from uuid import UUID

from horizon.core.clickhouse import Row, Serving, Value
from horizon.core.clickhouse_loads import COLUMNS, KEYS
from horizon.core.http.serving import query_serving
from horizon.core.tenancy import TenantContext

LISTED = "SELECT DISTINCT source FROM snapshot_files WHERE snapshot_id = {snapshot:UUID}"

# The table's order is (tenant_id, source, series_id, period_start), so each file is read from the cursor on.
_ROWS = (
    f"SELECT source, series_id, {COLUMNS}, period_start, quantity, value, observation_state "  # noqa: S608 - constants
    "FROM demand_history WHERE source IN {sources:Array(String)}"
)
_AFTER = (
    " AND (source != {first:String} OR series_id > {series:UInt64}"
    " OR (series_id = {series:UInt64} AND period_start > {period:Date}))"
)
_CODES = ("item_code", "location_code", "customer_code", "channel_code")
_SEARCH = " AND (" + " OR ".join(f"positionCaseInsensitiveUTF8({code}, {{search:String}}) > 0" for code in _CODES) + ")"
_PAGE = " ORDER BY indexOf({sources:Array(String)}, source), series_id, period_start LIMIT {limit:UInt32}"


@dataclass(frozen=True, slots=True)
class Position:
    """A row's place in a snapshot's rows: its file's position, then the table's order."""

    file: int
    series_id: int
    period_start: date


@dataclass(frozen=True, slots=True)
class DemandRow:
    source: str
    series_id: int
    codes: dict[str, str]  # every key a grain may have; '' where this grain has none
    period_start: date
    quantity: float | None
    value: float | None
    observation_state: str


async def listed_sources(serving: Serving, context: TenantContext, snapshot_id: UUID) -> set[str]:
    """The files ClickHouse holds for the snapshot: listed once they are loaded."""
    rows = await query_serving(serving, context, LISTED, {"snapshot": snapshot_id})
    return {str(row["source"]) for row in rows}


async def rows(
    serving: Serving,
    context: TenantContext,
    sources: Sequence[str],
    after: tuple[int, date] | None,
    limit: int,
    search: str | None,
) -> list[DemandRow]:
    """Up to `limit` rows of the files, in the files' given order; `after` is the last row read of the first file."""
    sql, params = _ROWS, dict[str, Value](sources=list(sources), limit=limit)
    if after is not None:
        sql += _AFTER
        params |= {"first": sources[0], "series": after[0], "period": after[1]}
    if search is not None:
        sql += _SEARCH
        params["search"] = search
    return [_row(row) for row in await query_serving(serving, context, sql + _PAGE, params)]


def _row(row: Row) -> DemandRow:
    return DemandRow(
        source=str(row["source"]),
        series_id=int(str(row["series_id"])),  # UInt64 comes quoted
        codes={key: str(row[key]) for key in KEYS},
        period_start=date.fromisoformat(str(row["period_start"])),
        quantity=_number(row["quantity"]),
        value=_number(row["value"]),
        observation_state=str(row["observation_state"]),
    )


def _number(value: object) -> float | None:
    return None if value is None else float(str(value))
