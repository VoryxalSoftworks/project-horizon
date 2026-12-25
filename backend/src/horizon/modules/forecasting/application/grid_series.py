"""A run's point forecast in the shape the planning grid reads (issue #414, 02-data-platform §4.3): one row per series
with its periods in an array, in ClickHouse's `forecast_series_by_code`, ordered by code, or in `forecast_series`, as
`HORIZON_SERIES_BY_CODE` says (issue #476). Loaded for the runs that plans are built on, which retention never prunes
(`run_pins`).

Like the other loads, it sends each part of the lake's `forecast` table as it is, as one insert of one block, and is
idempotent: `cells` says how many rows of its part each row stands for, so the parts that are there are counted
against the lake's manifest, before and after."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from uuid import UUID

import pyarrow as pa
import pyarrow.parquet as pq

from horizon.core.canonical.contracts import Bucket
from horizon.core.clickhouse import ClickHouse, Credentials, TenantIdentities, Value
from horizon.core.clickhouse_loads import (
    COLUMNS,
    KEYS,
    SERIES_ID,
    TENANT,
    ProjectionMismatch,
    complete,
    one_block,
    structure,
)
from horizon.core.lake import TenantLake
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.forecasting.application.projections import FORECAST_TABLE
from horizon.modules.forecasting.application.runs import get_run
from horizon.modules.forecasting.domain.runs import RunNotCompleted, RunStatus
from horizon.modules.ingestion import api as ingestion


@dataclass(frozen=True, slots=True)
class GridSeries:
    """What the grid needs to know of a loaded run: how many series, which periods the arrays hold, and
    which kinds of demand they are of."""

    series: int
    first_period: date
    periods: int
    bucket: Bucket
    demand_types: tuple[str, ...]  # of its series, by name; none for a grain without the type
    by_code: bool  # whether this load put it in `forecast_series_by_code`, or in `forecast_series`


async def load_grid_series(
    unit_of_work: UnitOfWork,
    storage: ObjectStorage,
    clickhouse: ClickHouse,
    identities: TenantIdentities,
    context: TenantContext,
    run_id: UUID,
    beat: Callable[[], None] = lambda: None,
) -> GridSeries:
    """Load the completed run's point forecast by series, and check it there. Raises `RunNotFound`, `RunNotCompleted`
    or `ProjectionMismatch`."""
    run = await get_run(unit_of_work, context, run_id)
    if run.status is not RunStatus.COMPLETED:
        raise RunNotCompleted("only a completed run is loaded for the grid")
    snapshot = await ingestion.get_snapshot(unit_of_work, context, run.snapshot_id)
    lake = TenantLake(storage, context)
    prefix = lake.layout.forecast_run_table(run.id, FORECAST_TABLE)
    parts = (await lake.table_manifest(prefix)).parts
    if any(part.sha256 is None for part in parts):
        raise ProjectionMismatch(f"run {run.id}: a forecast part has no checksum to load it by")
    expected = {str(part.sha256): part.rows for part in parts if part.rows}
    reader, batch = await identities.reader(context.tenant_id), await identities.batch(context.tenant_id)
    table = clickhouse.target("forecast_series")
    sent = complete(await _cells(clickhouse, reader, table, run.id), expected, f"run {run.id}")
    keys = ", ".join(f"ifNull(`{key}`, '') AS k_{key}" for key in KEYS)
    names = ", ".join(f"k_{key}" for key in KEYS)
    async for part, data in lake.read_part_bytes(prefix, skip=sent):
        if not part.rows:
            continue
        schema = pq.read_schema(pa.BufferReader(pa.py_buffer(data)))  # the footer only
        params: dict[str, Value] = {"run": run.id, "run_date": run.created_at.date(), "source": part.sha256}
        sql = (  # names are constants or checked (structure); the horizon is a number
            f"INSERT INTO {table} (tenant_id, run_id, run_date, source, series_id, {COLUMNS}, "  # noqa: S608
            "first_lag, first_period, cells, forecast) "
            f"SELECT {TENANT}, {{run:UUID}}, {{run_date:Date}}, {{source:String}}, id, {names}, min(at), "
            f"min(starts), count(), groupArrayInsertAt(0., {int(run.horizon)})(point, toUInt32(at - 1)) "
            f"FROM (SELECT {SERIES_ID} AS id, {keys}, assumeNotNull(lag) AS at, assumeNotNull(period_start) AS starts, "
            f"assumeNotNull(forecast) AS point FROM input('{structure(schema)}')) "
            f"GROUP BY id, {names} FORMAT Parquet"
        )
        await clickhouse.insert(
            batch, sql, data, params, one_block(part, f"{context.tenant_id}:{run.id}:{part.sha256}")
        )
        beat()
    if await _cells(clickhouse, reader, table, run.id) != expected:
        raise ProjectionMismatch(f"run {run.id}: ClickHouse does not hold the lake's rows")
    (found,) = await clickhouse.query(
        reader,
        "SELECT count() AS series, min(first_period) AS first, max(first_period) AS last, "  # noqa: S608 - a constant
        f"arraySort(groupUniqArray(toString(demand_type))) AS types FROM {table} "
        "WHERE run_id = {run:UUID} AND first_lag = 1",
        {"run": run.id},
    )
    if not int(str(found["series"])) or found["first"] != found["last"]:
        raise ProjectionMismatch(f"run {run.id}: its series do not start at the same period")
    first = date.fromisoformat(str(found["first"]))
    types = found["types"] if isinstance(found["types"], list) else []
    named = tuple(str(one) for one in types if one)  # empty for a grain without the type
    return GridSeries(int(str(found["series"])), first, run.horizon, snapshot.grain.bucket, named, clickhouse.by_code)


async def _cells(clickhouse: ClickHouse, reader: Credentials, table: str, run_id: UUID) -> dict[str, int]:
    rows = await clickhouse.query(
        reader,
        f"SELECT source, sum(cells) AS n FROM {table} WHERE run_id = {{run:UUID}} GROUP BY source",  # noqa: S608 - a constant
        {"run": run_id},
    )
    return {str(row["source"]): int(str(row["n"])) for row in rows}
