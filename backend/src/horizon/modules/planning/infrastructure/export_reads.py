"""What an export of a plan version reads of the serving store (issue #314): the numbers of its series, a block of them
at a time, as the tenant's reader. The SQL is put together from fixed pieces."""

from __future__ import annotations

import io

import pyarrow as pa
import pyarrow.parquet as pq

from horizon.core.clickhouse import Serving, Value
from horizon.core.clickhouse_loads import COLUMNS, KEYS
from horizon.core.ranges import DECIMALS
from horizon.core.tenancy import TenantContext
from horizon.modules.planning.infrastructure.edit_reads import Numbers

type Codes = tuple[str, ...]  # of a series, by KEYS

_AFTER = ", ".join(f"{{after_{key}:String}}" for key in KEYS)


async def count_series(serving: Serving, context: TenantContext, numbers: Numbers) -> int:
    (row,) = await serving.query(
        context,
        "SELECT countIf(first_lag = 1) AS series FROM forecast_series WHERE run_id = {run:UUID}",
        {"run": numbers.run_id},
    )
    return int(str(row["series"]))


async def read_block(
    serving: Serving, context: TenantContext, numbers: Numbers, after: Codes | None, limit: int
) -> pa.Table:
    """The next `limit` series by their codes: the codes, and by period of the run the `statistical` values and those of
    the plan, `consensus`, rounded as the grid does where it has edits. A series may have several rows in either
    table. The series are chosen first, by their codes alone, so a query holds the numbers of one block and not of the
    plan."""
    params: dict[str, Value] = {
        "run": numbers.run_id,
        "version": numbers.version_id,
        "seq": numbers.progress.seq,
        "failed": list(numbers.progress.failed),
        "periods": numbers.periods,
        "limit": limit,
    }
    later = ""
    if after is not None:
        later = f" AND ({COLUMNS}) > ({_AFTER})"
        params |= {f"after_{key}": code for key, code in zip(KEYS, after, strict=True)}
    chosen = (
        f"SELECT series_id FROM forecast_series WHERE run_id = {{run:UUID}} AND first_lag = 1{later} "  # noqa: S608 - fixed pieces
        f"ORDER BY {COLUMNS} LIMIT {{limit:UInt32}}"
    )
    sql = (
        f"WITH block AS ({chosen}) SELECT {COLUMNS}, sumForEach(forecasts) AS statistical, "  # noqa: S608 - fixed pieces
        f"if(max(edited) = 1, arrayMap((one, more) -> round(one + more, {DECIMALS}), statistical, sumForEach(added)), "
        "statistical) AS consensus FROM ("
        f"SELECT {COLUMNS}, forecast AS forecasts, arrayWithConstant({{periods:UInt32}}, 0.) AS added, 0 AS edited "
        "FROM forecast_series WHERE run_id = {run:UUID} AND series_id IN block UNION ALL "
        f"SELECT {COLUMNS}, arrayWithConstant({{periods:UInt32}}, 0.) AS forecasts, added, 1 AS edited FROM plan_edits "
        "WHERE plan_version_id = {version:UUID} AND seq <= {seq:UInt32} AND seq NOT IN {failed:Array(UInt32)} "
        f"AND series_id IN block) GROUP BY {COLUMNS} ORDER BY {COLUMNS}"
    )
    body = await serving.clickhouse.parquet(await serving.identities.reader(context.tenant_id), sql, params)
    return pq.read_table(io.BytesIO(body))
