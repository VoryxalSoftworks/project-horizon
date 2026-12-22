"""The serving projections of a forecast run (issue #18, 02-data-platform §4): its forecast, and the demand history
of its snapshot, loaded into ClickHouse for interactive queries. PostgreSQL still decides what is published: the
run's pointer moves only once `forecasting.run_projections` says its projections are loaded and checked.

A load sends the lake's Parquet as it is, part by part (each part checked against its SHA-256 first, never decoded
in Python), as the tenant's batch user, whose tenant ClickHouse takes from the user, never from the file or the
caller. It is idempotent:
- each part or file is one insert of one block, so it is in ClickHouse whole or not at all;
- rows carry their part's SHA-256 (`source`): the tenant's reader counts the rows of each source first, and a part
  whose rows are all there is not sent again;
- an insert retried after a lost answer is dropped by ClickHouse, by its deduplication token (tenant, run, part).
  The token guards a quick retry only: the table remembers its last 10,000 inserts, of every tenant;
- a month of history shared by several snapshots is projected once (`demand_history` by file, `snapshot_files`
  lists each snapshot's files).
Then the tenant's reader counts the rows of each source again, under its row policy, against the lake's manifests,
and the load is recorded. A count that differs fails the load (`projection_mismatch`) and it is not retried: the
rows are there. Counting by source reads only the sources' ranges of the sort key, so it stays cheap for a large
tenant, within the reader's 10 s.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from uuid import UUID

import pyarrow as pa
import pyarrow.parquet as pq

from horizon.core.clickhouse import ClickHouse, Credentials, TenantIdentities, Value
from horizon.core.lake import TablePart, TenantLake
from horizon.core.lake_files import LakeFile
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit import api as audit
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


class ProjectionPruned(ForecastingError):
    """The run's projections were deleted by retention: it is no longer served, and is not loaded again."""

    code = "projection_pruned"
    status = 409
    title = "Forecast run projections were pruned"


class ProjectionMismatch(ForecastingError):
    """ClickHouse holds another number of rows for the run than the lake: rows were lost or sent twice."""

    code = "projection_mismatch"
    status = 409
    title = "Forecast run projection does not match its results"


Beat = Callable[[], None]


def projection_ready(unit_of_work: UnitOfWork) -> Callable[[TenantContext, UUID], Awaitable[bool]]:
    """The `runs.Projection` publication waits for: the run's projections are loaded and checked, and retention has
    not deleted them since."""

    async def ready(context: TenantContext, run_id: UUID) -> bool:
        async with unit_of_work.transaction(context) as connection:
            loaded = await projections_table.get_loaded(connection, run_id) is not None
            return loaded and not await projections_table.is_pruned(connection, run_id)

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
    A run already recorded is not loaded again. Raises `RunNotFound`, `RunNotCompleted`, `ProjectionPruned` or
    `ProjectionMismatch`."""
    async with unit_of_work.transaction(context) as connection:
        run = await runs_table.get_run(connection, run_id)
        done = await projections_table.get_loaded(connection, run_id)
        pruned = await projections_table.is_pruned(connection, run_id)
    run = _loadable(run, pruned)
    if done is not None:
        return done
    reader, batch = await identities.reader(context.tenant_id), await identities.batch(context.tenant_id)
    lake = TenantLake(storage, context)
    snapshot = await ingestion.get_snapshot(unit_of_work, context, run.snapshot_id)
    files = list({file.file.sha256: file.file for file in snapshot.files}.values())  # a file listed twice is one
    tenant = context.tenant_id
    parts = (await lake.table_manifest(lake.layout.forecast_run_table(run.id, FORECAST_TABLE))).parts
    if any(part.sha256 is None for part in parts):
        raise ProjectionMismatch(f"run {run.id}: a forecast part has no checksum to load it by")
    expected_parts = {str(part.sha256): part.rows for part in parts if part.rows}  # an empty part adds nothing
    expected_files = {file.sha256: file.rows for file in files if file.rows}
    await _load_forecast(clickhouse, reader, batch, lake, tenant, run, expected_parts, beat)
    await _load_history(clickhouse, reader, batch, lake, tenant, run, files, beat)
    await _check(clickhouse, reader, run, expected_parts, expected_files)
    loaded = Loaded(sum(expected_parts.values()), len(files), sum(expected_files.values()))
    async with unit_of_work.transaction(context) as connection:
        await projections_table.record_loaded(connection, context.tenant_id, run_id, loaded)
    return loaded


def _loadable(run: RunRecord | None, pruned: bool) -> RunRecord:
    if run is None:
        raise RunNotFound("no such forecast run")
    if run.status is not RunStatus.COMPLETED:
        raise RunNotCompleted("only a completed run is projected")
    if pruned:
        raise ProjectionPruned("the run's projections were pruned")
    return run


async def request_redrive(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    run_id: UUID,
    start: Callable[[], Awaitable[str]],
    *,
    actor: audit.Actor,
) -> str:
    """Start a re-drive of the run's load (`start`, which returns the workflow's id) and audit the request. Refuses
    a run that is unknown, not completed or pruned, before anything starts."""
    async with unit_of_work.transaction(context) as connection:
        run = await runs_table.get_run(connection, run_id)
        pruned = await projections_table.is_pruned(connection, run_id)
    _loadable(run, pruned)
    workflow_id = await start()
    async with unit_of_work.transaction(context) as connection:
        await audit.record(
            connection,
            context.tenant_id,
            actor,
            "projection.redrive_requested",
            target=("forecast_run", run_id),
            details={"workflow_id": workflow_id},
        )
    return workflow_id


async def redrive_run(
    unit_of_work: UnitOfWork,
    storage: ObjectStorage,
    clickhouse: ClickHouse,
    identities: TenantIdentities,
    context: TenantContext,
    run_id: UUID,
    *,
    actor: audit.Actor,
    beat: Beat = lambda: None,
) -> Loaded:
    """The run's load once more (`project_run`: what is there is not sent again), audited. A run whose load was
    already recorded is not loaded again; the event says so."""
    async with unit_of_work.transaction(context) as connection:
        before = await projections_table.get_loaded(connection, run_id)
    loaded = await project_run(unit_of_work, storage, clickhouse, identities, context, run_id, beat)
    async with unit_of_work.transaction(context) as connection:
        details: dict[str, str | int | None] = {
            "forecast_rows": loaded.forecast_rows,
            "history_rows": loaded.history_rows,
            "already_loaded": int(before is not None),
        }
        await audit.record(
            connection,
            context.tenant_id,
            actor,
            "projection.reloaded",
            target=("forecast_run", run_id),
            details=details,
        )
    return loaded


async def _load_forecast(
    clickhouse: ClickHouse,
    reader: Credentials,
    batch: Credentials,
    lake: TenantLake,
    tenant: UUID,
    run: RunRecord,
    expected: dict[str, int],
    beat: Beat,
) -> None:
    prefix = lake.layout.forecast_run_table(run.id, FORECAST_TABLE)
    sent = _complete(await _forecast_counts(clickhouse, reader, run), expected, run)
    async for part, data in lake.read_part_bytes(prefix, skip=sent):
        if not part.rows:
            continue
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
        await clickhouse.insert(batch, sql, data, params, _one_block(part, token))
        beat()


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
    expected = {file.sha256: file.rows for file in files}
    sent = _complete(await _history_counts(clickhouse, reader, sources), expected, run)
    async for file, data in lake.read_file_bytes([file for file in files if file.sha256 not in sent]):
        schema = pq.read_schema(pa.BufferReader(pa.py_buffer(data)))
        sql = (  # names are constants or checked (_structure); every value is a parameter
            f"INSERT INTO demand_history (tenant_id, source, series_id, {_COLUMNS}, period_start, quantity, "  # noqa: S608
            "value, observation_state) "
            f"SELECT {_TENANT}, {{source:String}}, {_SERIES_ID}, {_KEY_VALUES}, period_start, quantity, value, "
            f"observation_state FROM input('{_structure(schema)}') FORMAT Parquet"
        )
        token = f"{tenant}:{file.sha256}"
        await clickhouse.insert(batch, sql, data, {"source": file.sha256}, _one_block(file, token))
        beat()
    if sources:  # a snapshot projected twice: the table replaces duplicates, and readers use IN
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
    parts: dict[str, int],
    files: dict[str, int],
) -> None:
    """Count, as the tenant's reader (so under its row policy), what the lake says should be there."""
    listed = await clickhouse.query(
        reader,
        "SELECT source FROM snapshot_files WHERE snapshot_id = {snapshot:UUID} GROUP BY source",
        {"snapshot": run.snapshot_id},
    )
    found = {
        "forecast": await _forecast_counts(clickhouse, reader, run) == parts,
        "history": await _history_counts(clickhouse, reader, list(files)) == files,
        "files": {str(row["source"]) for row in listed} == set(files),
    }
    differing = sorted(name for name, same in found.items() if not same)
    if differing:
        raise ProjectionMismatch(f"run {run.id}: ClickHouse does not hold the lake's rows ({', '.join(differing)})")


async def _forecast_counts(clickhouse: ClickHouse, reader: Credentials, run: RunRecord) -> dict[str, int]:
    rows = await clickhouse.query(
        reader,
        "SELECT source, count() AS n FROM forecast WHERE run_id = {run:UUID} GROUP BY source",
        {"run": run.id},
    )
    return {str(row["source"]): int(str(row["n"])) for row in rows}


async def _history_counts(clickhouse: ClickHouse, reader: Credentials, sources: list[str]) -> dict[str, int]:
    if not sources:
        return {}
    rows = await clickhouse.query(
        reader,
        "SELECT source, count() AS n FROM demand_history WHERE source IN {sources:Array(String)} GROUP BY source",
        {"sources": sources},
    )
    return {str(row["source"]): int(str(row["n"])) for row in rows}


def _complete(counted: dict[str, int], expected: dict[str, int], run: RunRecord) -> set[str]:
    """The sources already loaded whole. Inserts are single blocks, so a source is all there or absent: another
    count means rows were lost or sent twice, which a load cannot repair."""
    if any(source not in expected or rows != expected[source] for source, rows in counted.items()):
        raise ProjectionMismatch(f"run {run.id}: ClickHouse holds rows the lake does not list")
    return set(counted)


def _one_block(part: TablePart | LakeFile, token: str) -> dict[str, str | int]:
    """Settings that make the insert of `part` one block, so one ClickHouse part, atomic: one thread, and
    squashing that ends only with the data. Its deduplication token then names the whole part."""
    rows = part.rows + 1
    return {
        "insert_deduplication_token": token,
        "max_insert_threads": 1,
        "max_insert_block_size": rows,
        "min_insert_block_size_rows": rows,
        "min_insert_block_size_bytes": 0,
    }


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
