"""What an export of a plan version reads of the serving store (issue #314): the numbers of its series, a block of them
at a time, as the tenant's reader. The SQL is put together from fixed pieces."""

from __future__ import annotations

import io
from collections.abc import Sequence
from typing import cast
from uuid import UUID

import pyarrow as pa
import pyarrow.parquet as pq

from horizon.core.clickhouse import Serving, Value
from horizon.core.clickhouse_loads import COLUMNS, KEYS
from horizon.core.ranges import DECIMALS
from horizon.core.tenancy import TenantContext
from horizon.modules.planning.infrastructure.edit_reads import Ask, Numbers
from horizon.modules.planning.infrastructure.grid_reads import Applied, added_parts

type Codes = tuple[str, ...]  # of a series, by KEYS


def _bound(name: str, sign: str, codes: Codes, params: dict[str, Value]) -> str:
    """The series on one side of `codes`. The first code is also compared on its own: on a table ordered by the codes,
    ClickHouse skips what is outside for that, and not for the codes together (#478)."""
    params |= {f"{name}_{key}": code for key, code in zip(KEYS, codes, strict=True)}
    together = ", ".join(f"{{{name}_{key}:String}}" for key in KEYS)
    return f" AND {KEYS[0]} {sign[0]}= {{{name}_{KEYS[0]}:String}} AND ({COLUMNS}) {sign} ({together})"


async def last_of_block(
    serving: Serving, context: TenantContext, numbers: Numbers, after: Codes | None, limit: int
) -> Codes | None:
    """The codes of the last of the next `limit` series, by their codes; None when there are no more."""
    params: dict[str, Value] = {"run": numbers.run_id, "limit": limit}
    later = "" if after is None else _bound("after", ">", after, params)
    sql = (
        f"SELECT {COLUMNS} FROM (SELECT {COLUMNS} FROM {numbers.forecast_table} "  # noqa: S608 - fixed pieces
        f"WHERE run_id = {{run:UUID}} AND first_lag = 1{later} ORDER BY {COLUMNS} LIMIT {{limit:UInt32}}) "
        f"ORDER BY {', '.join(f'{key} DESC' for key in KEYS)} LIMIT 1"
    )
    found = await serving.query(context, sql, params)
    return tuple(str(found[0][key]) for key in KEYS) if found else None


async def read_block(
    serving: Serving, context: TenantContext, numbers: Numbers, after: Codes | None, last: Codes
) -> pa.Table:
    """The series after `after`, up to `last`, by their codes: the codes, and by period of the run the `statistical`
    values and those of the plan, `consensus`, rounded as the grid does where it has edits. A series may have several
    rows in each table. A query holds the numbers of one block and not of the plan, and takes the edits up to the last
    fold from it, not one by one."""
    params: dict[str, Value] = {"run": numbers.run_id, "periods": numbers.periods}
    block = "" if after is None else _bound("after", ">", after, params)
    block += _bound("last", "<=", last, params)
    edits = "".join(
        f" UNION ALL SELECT {COLUMNS}, arrayWithConstant({{periods:UInt32}}, 0.) AS forecasts, added, 1 AS edited "  # noqa: S608
        f"FROM {table} WHERE {of}{block}"
        for table, of in added_parts(Applied(numbers.version_id, numbers.progress), params)
    )
    sql = (
        f"SELECT {COLUMNS}, sumForEach(forecasts) AS statistical, "  # noqa: S608 - fixed pieces
        f"if(max(edited) = 1, arrayMap((one, more) -> round(one + more, {DECIMALS}), statistical, sumForEach(added)), "
        "statistical) AS consensus FROM ("
        f"SELECT {COLUMNS}, forecast AS forecasts, arrayWithConstant({{periods:UInt32}}, 0.) AS added, 0 AS edited "
        f"FROM {numbers.forecast_table} WHERE run_id = {{run:UUID}}{block}{edits}) "
        f"GROUP BY {COLUMNS} ORDER BY {COLUMNS}"
    )
    body = await serving.clickhouse.parquet(await serving.identities.reader(context.tenant_id), sql, params)
    return pq.read_table(io.BytesIO(body))


async def read_item_locations(
    serving: Serving, context: TenantContext, numbers: Numbers, first: str, last: str
) -> pa.Table:
    """The item-locations of the items from `first` to `last`, by their codes and demand type: the plan's numbers by
    period of the run, `demand`, added up over customers and channels, and how many `series` that is."""
    params: dict[str, Value] = {"run": numbers.run_id, "periods": numbers.periods, "first": first, "last": last}
    keys = "item_code, location_code, demand_type"
    items = " AND item_code >= {first:String} AND item_code <= {last:String}"
    edits = "".join(
        f" UNION ALL SELECT {keys}, added AS amounts, 0 AS counted FROM {table} WHERE {of}{items}"  # noqa: S608
        for table, of in added_parts(Applied(numbers.version_id, numbers.progress), params)
    )
    sql = (
        f"SELECT item_code, location_code, toString(demand_type) AS demand_type, "  # noqa: S608 - fixed pieces
        f"arrayMap(one -> round(one, {DECIMALS}), sumForEach(amounts)) AS demand, sum(counted) AS series FROM ("
        f"SELECT {keys}, forecast AS amounts, first_lag = 1 AS counted FROM {numbers.forecast_table} "
        f"WHERE run_id = {{run:UUID}}{items}{edits}) GROUP BY {keys} ORDER BY {keys}"
    )
    body = await serving.clickhouse.parquet(await serving.identities.reader(context.tenant_id), sql, params)
    return pq.read_table(io.BytesIO(body))


async def count_series(ask: Ask, run_id: UUID, forecast_table: str) -> int:
    """How many series of the run ClickHouse holds."""
    sql = f"SELECT count() AS series FROM {forecast_table} WHERE run_id = {{run:UUID}} AND first_lag = 1"  # noqa: S608 - fixed pieces
    [row] = await ask(sql, {"run": run_id})
    return int(str(row["series"]))


async def locations_with(
    ask: Ask, run_id: UUID, forecast_table: str, items: Sequence[str], locations: Sequence[str]
) -> frozenset[str]:
    """Those of the locations where the run has one of the items."""
    rows = await ask(
        f"SELECT DISTINCT location_code FROM {forecast_table} WHERE run_id = {{run:UUID}} "  # noqa: S608 - fixed pieces
        "AND item_code IN {items:Array(String)} AND location_code IN {locations:Array(String)}",
        {"run": run_id, "items": list(items), "locations": list(locations)},
    )
    return frozenset(str(row["location_code"]) for row in rows)


async def read_items(
    ask: Ask,
    numbers: Numbers,
    items: Sequence[str],
    locations: Sequence[str] | None,
    *,
    by_location: bool,
    periods: int,
) -> list[tuple[str, str | None, tuple[float, ...]]]:
    """The plan's numbers of these items in its first `periods`, by item and, if asked, by location: added up over
    everything else, and rounded as the grid does."""
    params: dict[str, Value] = {"run": numbers.run_id, "items": list(items), "shown": periods}
    where = " AND item_code IN {items:Array(String)}"
    if locations is not None:
        params["locations"] = list(locations)
        where += " AND location_code IN {locations:Array(String)}"
    keys = "item_code, location_code" if by_location else "item_code"
    edits = "".join(
        f" UNION ALL SELECT {keys}, added AS amounts, 0 AS counted FROM {table} WHERE {of}{where}"  # noqa: S608
        for table, of in added_parts(Applied(numbers.version_id, numbers.progress), params)
    )
    rows = await ask(
        f"SELECT {keys}, arrayMap(one -> round(one, {DECIMALS}), arraySlice(sumForEach(amounts), 1, "  # noqa: S608 - fixed pieces
        f"{{shown:UInt32}})) AS demand FROM (SELECT {keys}, forecast AS amounts, 1 AS counted "
        f"FROM {numbers.forecast_table} WHERE run_id = {{run:UUID}}{where}{edits}) "
        f"GROUP BY {keys} HAVING sum(counted) > 0 ORDER BY {keys}",
        params,
    )
    return [
        (
            str(row["item_code"]),
            str(row["location_code"]) if by_location else None,
            tuple(float(one) for one in cast("list[float]", row["demand"])),
        )
        for row in rows
    ]
