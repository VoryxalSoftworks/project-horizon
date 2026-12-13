"""The serving projections of a forecast run (issue #18, 02-data-platform §4): its forecast, and the demand history
of its snapshot, loaded into ClickHouse for interactive queries. PostgreSQL still decides what is published: the
run's pointer moves only once `forecasting.run_projections` says its projections are loaded and checked.

A load sends the lake's Parquet as it is, part by part (each part checked against its SHA-256 first, never decoded
in Python), as the tenant's batch user, whose tenant ClickHouse takes from the user, never from the file or the
caller. It is idempotent:
- each part or file is sent once: rows carry their part's SHA-256 (`source`), and the tenant's reader lists what is
  there before anything is sent;
- an insert retried after a lost answer is dropped by ClickHouse, by its deduplication token (tenant, run, part);
- a month of history shared by several snapshots is projected once (`demand_history` by file, `snapshot_files`
  lists each snapshot's files).
Then the tenant's reader counts the rows, under its row policy, against the lake's manifests, and the load is
recorded. A count that differs fails the load (`projection_mismatch`): it is not retried, since the rows are there.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from uuid import UUID

import pyarrow as pa
import pyarrow.parquet as pq

from horizon.core.clickhouse import ClickHouse, Credentials, TenantIdentities, Value
from horizon.core.lake import TenantLake
from horizon.core.lake_files import LakeFile
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.forecasting.domain.errors import ForecastingError
from horizon.modules.forecasting.domain.runs import RunNotCompleted, RunNotFound, RunRecord, RunStatus
from horizon.modules.forecasting.infrastructure import projections_table, runs_table
from horizon.modules.forecasting.infrastructure.projections_table import Loaded
from horizon.modules.ingestion import api as ingestion

FORECAST_TABLE = "forecast"  # the run's table in the lake (application.forecast.FORECAST)
KEYS = ("item_code", "location_code", "customer_code", "channel_code", "demand_type")  # a grain's keys, at most
_QUANTILE = re.compile(r"p(\d+(?:\.\d+)?)")
_COLUMN = re.compile(r"[a-z_][a-z0-9_.]{0,62}")
_TYPES = {
    pa.string(): "String",
    pa.large_string(): "String",
    pa.date32(): "Date32",
    pa.int32(): "Int32",
    pa.int64(): "Int64",
    pa.float64(): "Float64",
}
_SERIES_ID = "cityHash64(" + ", ".join(f"ifNull(`{key}`, '')" for key in KEYS) + ")"
_KEY_VALUES = ", ".join(f"ifNull(`{key}`, '')" for key in KEYS)
_COLUMNS = ", ".join(KEYS)
_TENANT = "toUUID(getSetting('SQL_tenant_id'))"  # the inserting user's own tenant: nothing else is accepted


class ProjectionMismatch(ForecastingError):
    """ClickHouse holds another number of rows for the run than the lake: rows were lost or sent twice."""

    code = "projection_mismatch"
    status = 409
    title = "Forecast run projection does not match its results"


Beat = Callable[[], None]


def projection_ready(unit_of_work: UnitOfWork) -> Callable[[TenantContext, UUID], Awaitable[bool]]:
    """The `runs.Projection` publication waits for: the run's projections are loaded and checked."""

    async def ready(context: TenantContext, run_id: UUID) -> bool:
        async with unit_of_work.transaction(context) as connection:
            return await projections_table.get_loaded(connection, run_id) is not None

    return ready


async def project_run(
    unit_of_work: UnitOfWork,
    storage: ObjectStorage,
    clickhouse: ClickHouse,
    identities: TenantIdentities,
    context: TenantContext,
    run_id: UUID,
    beat: Beat = lambda: None,
) -> Loaded:
    """Load the completed run's forecast and its snapshot's history into ClickHouse, check them there, record it.
    A run already recorded is not loaded again. Raises `RunNotFound`, `RunNotCompleted` or `ProjectionMismatch`."""
    async with unit_of_work.transaction(context) as connection:
        run = await runs_table.get_run(connection, run_id)
        done = await projections_table.get_loaded(connection, run_id)
    if run is None:
        raise RunNotFound("no such forecast run")
    if run.status is not RunStatus.COMPLETED:
        raise RunNotCompleted("only a completed run is projected")
    if done is not None:
        return done
    reader, batch = await identities.reader(context.tenant_id), await identities.batch(context.tenant_id)
    lake = TenantLake(storage, context)
    snapshot = await ingestion.get_snapshot(unit_of_work, context, run.snapshot_id)
    files = [file.file for file in snapshot.files]
    tenant = context.tenant_id
    forecast_rows = await _load_forecast(clickhouse, reader, batch, lake, tenant, run, beat)
    await _load_history(clickhouse, reader, batch, lake, tenant, run, files, beat)
    history_rows = sum(file.rows for file in files)
    await _check(clickhouse, reader, run, [file.sha256 for file in files], forecast_rows, history_rows)
    loaded = Loaded(forecast_rows, len(files), history_rows)
    async with unit_of_work.transaction(context) as connection:
        await projections_table.record_loaded(connection, context.tenant_id, run_id, loaded)
    return loaded


async def _load_forecast(
    clickhouse: ClickHouse,
    reader: Credentials,
    batch: Credentials,
    lake: TenantLake,
    tenant: UUID,
    run: RunRecord,
    beat: Beat,
) -> int:
    prefix = lake.layout.forecast_run_table(run.id, FORECAST_TABLE)
    manifest = await lake.table_manifest(prefix)
    there = await clickhouse.query(
        reader, "SELECT DISTINCT source FROM forecast WHERE run_id = {run:UUID}", {"run": run.id}
    )
    sent = {str(row["source"]) for row in there}
    async for part, data in lake.read_part_bytes(prefix, skip=sent):
        schema = pq.read_schema(pa.BufferReader(pa.py_buffer(data)))  # the footer only
        quantiles = [name for name in schema.names if _QUANTILE.fullmatch(name)]
        levels = [float(name[1:]) / 100 for name in quantiles]
        sql = (  # noqa: S608 - names are constants or checked (_structure); every value is a parameter
            "INSERT INTO forecast (tenant_id, run_id, run_date, source, series_id, " + _COLUMNS + ", period_start, "
            "lag, model, forecast, quantile_levels, quantiles) "
            f"SELECT {_TENANT}, {{run:UUID}}, {{run_date:Date}}, {{source:String}}, {_SERIES_ID}, {_KEY_VALUES}, "
            "period_start, lag, model, forecast, {levels:Array(Float64)}, "
            "[" + ", ".join(f"`{name}`" for name in quantiles) + "]::Array(Float64) "
            f"FROM input('{_structure(schema)}') FORMAT Parquet"
        )
        params: dict[str, Value] = {
            "run": run.id,
            "run_date": run.created_at.date(),
            "source": part.sha256,
            "levels": levels,
        }
        token = f"{tenant}:{run.id}:{part.sha256}"
        await clickhouse.insert(batch, sql, data, params, {"insert_deduplication_token": token})
        beat()
    return manifest.rows


async def _load_history(
    clickhouse: ClickHouse,
    reader: Credentials,
    batch: Credentials,
    lake: TenantLake,
    tenant: UUID,
    run: RunRecord,
    files: list[LakeFile],
    beat: Beat,
) -> None:
    sources = [file.sha256 for file in files]
    there = await clickhouse.query(
        reader,
        "SELECT DISTINCT source FROM demand_history WHERE source IN {sources:Array(String)}",
        {"sources": sources},
    )
    sent = {str(row["source"]) for row in there}
    async for file, data in lake.read_file_bytes([file for file in files if file.sha256 not in sent]):
        schema = pq.read_schema(pa.BufferReader(pa.py_buffer(data)))
        sql = (  # names are constants or checked (_structure); every value is a parameter
            f"INSERT INTO demand_history (tenant_id, source, series_id, {_COLUMNS}, period_start, quantity, "  # noqa: S608
            "value, observation_state) "
            f"SELECT {_TENANT}, {{source:String}}, {_SERIES_ID}, {_KEY_VALUES}, period_start, quantity, value, "
            f"observation_state FROM input('{_structure(schema)}') FORMAT Parquet"
        )
        token = f"{tenant}:{file.sha256}"
        await clickhouse.insert(batch, sql, data, {"source": file.sha256}, {"insert_deduplication_token": token})
        beat()
    if sources:  # a file listed twice is one file: the table replaces duplicates, and readers use IN
        await clickhouse.execute(
            batch,
            f"INSERT INTO snapshot_files (tenant_id, snapshot_id, source) SELECT {_TENANT}, {{snapshot:UUID}}, "
            "arrayJoin({sources:Array(String)})",
            {"snapshot": run.snapshot_id, "sources": sources},
        )


async def _check(
    clickhouse: ClickHouse,
    reader: Credentials,
    run: RunRecord,
    sources: list[str],
    forecast_rows: int,
    history_rows: int,
) -> None:
    """Count, as the tenant's reader (so under its row policy), what the lake says should be there."""
    counted = await clickhouse.query(
        reader,
        "SELECT (SELECT count() FROM forecast WHERE run_id = {run:UUID}) AS forecast, "
        "(SELECT count() FROM demand_history WHERE source IN {sources:Array(String)}) AS history, "
        "(SELECT uniqExact(source) FROM snapshot_files WHERE snapshot_id = {snapshot:UUID}) AS files",
        {"run": run.id, "sources": sources, "snapshot": run.snapshot_id},
    )
    found = counted[0]
    expected = {"forecast": forecast_rows, "history": history_rows, "files": len(set(sources))}
    differing = sorted(name for name, rows in expected.items() if int(str(found[name])) != rows)
    if differing:
        raise ProjectionMismatch(f"run {run.id}: ClickHouse does not hold the lake's rows ({', '.join(differing)})")


def _structure(schema: pa.Schema) -> str:
    """The `input()` structure of a Parquet file, from its schema. Column names are checked, never quoted from
    the file as they are: the structure is part of the SQL."""
    columns = []
    for column in schema:
        if not _COLUMN.fullmatch(column.name) or column.type not in _TYPES:
            raise ProjectionMismatch(f"a lake part has a column ClickHouse cannot load ({column.type})")
        kind = _TYPES[column.type]
        columns.append(f"`{column.name}` {f'Nullable({kind})' if column.nullable else kind}")
    return ", ".join(columns)
