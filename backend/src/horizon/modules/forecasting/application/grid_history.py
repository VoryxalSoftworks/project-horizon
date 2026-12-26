"""What each series of a run sold in the periods before the run's first, in the shape that a plan's edits read (issue
#107, 02-data-platform §4.3): one row per series in ClickHouse's `history_series_by_code`, with its periods in an array.

It comes from the run's own data snapshot, which stays while the run does, so the history of a plan never changes and
can be made again. ClickHouse adds it up from `demand_history`, as the tenant's reader, a range of series at a time,
which is that table's order. The worker sends each range back as one insert of one block, whole or absent."""

from __future__ import annotations

import io
from collections.abc import Callable
from datetime import date
from functools import partial
from uuid import UUID

import pyarrow.parquet as pq

from horizon.core.clickhouse import ClickHouse, Serving, TenantIdentities, Value
from horizon.core.clickhouse_loads import COLUMNS, KEYS, TENANT, ProjectionMismatch
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.forecasting.application.runs import get_run
from horizon.modules.ingestion import api as ingestion

# Series times periods in one query, and in one insert. Fixed, as the slices of an edit are: two loads at once have to
# cut alike, or ClickHouse does not know the inserts of one for repeats of the other's.
RANGE_CELLS = 2_500_000
_IDS = 2**64  # a series id is a hash: ranges of the same length have about as many series
_PLACES = {
    "day": "dateDiff('day', {first:Date}, period_start)",
    "week": "intDiv(dateDiff('day', {first:Date}, period_start), 7)",
    "month": "dateDiff('month', {first:Date}, period_start)",
}
_ROWS = ", ".join(f"{name} String" for name in COLUMNS.split(", "))


async def load_grid_history(
    unit_of_work: UnitOfWork,
    storage: ObjectStorage,
    clickhouse: ClickHouse,
    identities: TenantIdentities,
    context: TenantContext,
    run_id: UUID,
    forecast_table: str,
    first: date,
    before: date,
    periods: int,
    beat: Callable[[], None] = lambda: None,
    *,
    again: str = "",
) -> int:
    """Load the `periods` from `first` to before `before` of the run's series, which are in `forecast_table`, and count
    them there. How many series have a record. Safe to repeat: what is there stays. `again` names a load
    that puts back rows that ClickHouse lost: it remembers their inserts, and would take these for repeats. Raises
    RunNotFound or ProjectionMismatch."""
    run = await get_run(unit_of_work, context, run_id)
    snapshot = await ingestion.get_snapshot(unit_of_work, context, run.snapshot_id)
    await ingestion.load_history(storage, clickhouse, identities, context, snapshot, beat)
    ask = partial(Serving(clickhouse, identities).query, context)

    async def count(sql: str, params: dict[str, Value]) -> int:
        (row,) = await ask(f"SELECT count() AS n FROM ({sql})", params)  # noqa: S608 - fixed pieces
        return int(str(row["n"]))

    ids = "series_id >= {low:UInt64} AND series_id <= {high:UInt64}"
    held = f"SELECT series_id FROM history_series_by_code WHERE run_id = {{run:UUID}} AND {ids}"  # noqa: S608
    sales = (
        "FROM demand_history WHERE source IN (SELECT source FROM snapshot_files WHERE snapshot_id = {snapshot:UUID}) "  # noqa: S608
        f"AND {ids} AND period_start >= {{first:Date}} AND period_start < {{before:Date}} "
        f"AND series_id IN (SELECT series_id FROM {forecast_table} WHERE run_id = {{run:UUID}} AND {ids}) "
        "GROUP BY series_id"
    )
    # A snapshot has one row per series and period. The codes are the series' own: grouping by them too takes longer.
    codes = ", ".join(f"any(demand_history.{name}) AS {name}" for name in KEYS)
    at = f"toUInt32({_PLACES[snapshot.grain.bucket]})"
    found = (
        f"SELECT series_id, {codes}, groupArrayInsertAt(0., {int(periods)})(ifNull(quantity, 0.), {at}) AS sold {sales}"
    )
    (row,) = await ask(
        f"SELECT count() AS n FROM {forecast_table} WHERE run_id = {{run:UUID}} AND first_lag = 1",  # noqa: S608
        {"run": run_id},
    )
    ranges = max(1, -(-int(str(row["n"])) * periods // RANGE_CELLS))
    total = 0
    for place in range(ranges):
        params: dict[str, Value] = {
            "run": run_id,
            "low": _IDS * place // ranges,
            "high": _IDS * (place + 1) // ranges - 1,
            "snapshot": snapshot.id,
            "first": first,
            "before": before,
        }
        wanted = await count(f"SELECT series_id {sales}", params)
        if wanted and not await count(held, params):
            rows = await clickhouse.parquet(await identities.reader(context.tenant_id), found, params)
            block = pq.read_metadata(io.BytesIO(rows)).num_rows + 1
            await clickhouse.insert(
                await identities.batch(context.tenant_id),
                f"INSERT INTO history_series_by_code (tenant_id, run_id, series_id, {COLUMNS}, sold) "  # noqa: S608
                f"SELECT {TENANT}, {{run:UUID}}, series_id, {COLUMNS}, sold "
                f"FROM input('series_id UInt64, {_ROWS}, sold Array(Float64)') FORMAT Parquet",
                memoryview(rows),
                {"run": run_id},
                {
                    "insert_deduplication_token": f"{context.tenant_id}:{run_id}:history:{place}/{ranges}{again}",
                    "max_insert_threads": 1,
                    "max_insert_block_size": block,
                    "min_insert_block_size_rows": block,
                    "min_insert_block_size_bytes": 0,
                },
            )
            del rows  # before the next range is read
        if await count(held, params) != wanted:
            raise ProjectionMismatch(f"run {run_id}: ClickHouse does not hold the history of its series")
        total += wanted
        beat()
    return total
