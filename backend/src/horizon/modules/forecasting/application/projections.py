"""The serving projections of a forecast run (issue #18, 02-data-platform §4): its forecast, the errors of its backtest
(#401), its inventory policies (#455) and the demand history of its snapshot, loaded into ClickHouse for interactive
queries. PostgreSQL still decides what is published: the run's pointer moves only once `forecasting.run_projections`
says its projections are loaded and checked.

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

import logging
import re
from collections.abc import Awaitable, Callable
from uuid import UUID

import pyarrow as pa
import pyarrow.parquet as pq

from horizon.core.clickhouse import ClickHouse, ClickHouseError, Credentials, TenantIdentities, Value
from horizon.core.clickhouse_loads import (
    COLUMNS,
    KEY_VALUES,
    SERIES_ID,
    TENANT,
    ProjectionMismatch,
    complete,
    one_block,
    structure,
)
from horizon.core.errors import HorizonError
from horizon.core.lake import TenantLake
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit import api as audit
from horizon.modules.forecasting.domain.errors import ForecastingError
from horizon.modules.forecasting.domain.run_policies import POLICY_KEYS, POLICY_VALUES
from horizon.modules.forecasting.domain.runs import RunNotCompleted, RunNotFound, RunRecord, RunStatus
from horizon.modules.forecasting.infrastructure import projections_table, runs_table
from horizon.modules.forecasting.infrastructure.projections_table import Loaded
from horizon.modules.ingestion import api as ingestion

FORECAST_TABLE = "forecast"  # the run's tables in the lake (application.forecast.FORECAST and ERRORS), and those here
ERRORS_TABLE = "forecast_errors"
POLICIES_TABLE = "inventory_policies"  # written by the inventory module's step of the run
logger = logging.getLogger("horizon.forecasting")
_QUANTILE = re.compile(r"p(\d+(?:\.\d+)?)")


class ProjectionPruned(ForecastingError):
    """The run's projections were deleted by retention: it is no longer served, and is not loaded again."""

    code = "projection_pruned"
    status = 409
    title = "Forecast run projections were pruned"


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
    A run already recorded is not loaded again, but for its inventory policies when they are missing: it may have been
    loaded before they had a projection (#455). The newest stock balances are loaded with either when missing (#489).
    Raises `RunNotFound`, `RunNotCompleted`, `ProjectionPruned` or `ProjectionMismatch`."""
    async with unit_of_work.transaction(context) as connection:
        run = await runs_table.get_run(connection, run_id)
        done = await projections_table.get_loaded(connection, run_id)
        pruned = await projections_table.is_pruned(connection, run_id)
    run = _loadable(run, pruned)
    lake = TenantLake(storage, context)
    if await lake.has_table(lake.layout.forecast_run_table(run.id, POLICIES_TABLE)):  # not in a run before #33
        await _load(clickhouse, identities, lake, context.tenant_id, run, POLICIES_TABLE, beat)
    if done is not None:
        await _load_balances(unit_of_work, storage, clickhouse, identities, context, run_id, beat)
        return done
    snapshot = await ingestion.get_snapshot(unit_of_work, context, run.snapshot_id)
    if await lake.has_table(lake.layout.forecast_run_table(run.id, ERRORS_TABLE)):  # not in a run before #401
        await _load(clickhouse, identities, lake, context.tenant_id, run, ERRORS_TABLE, beat)
    rows = await _load(clickhouse, identities, lake, context.tenant_id, run, FORECAST_TABLE, beat)
    # Loaded when the snapshot was committed, unless that load failed: then its files are sent now.
    history = await ingestion.load_history(storage, clickhouse, identities, context, snapshot, beat)
    loaded = Loaded(rows, history.files, history.rows)
    async with unit_of_work.transaction(context) as connection:
        await projections_table.record_loaded(connection, context.tenant_id, run_id, loaded)
    await _load_balances(unit_of_work, storage, clickhouse, identities, context, run_id, beat)
    return loaded


async def _load_balances(
    unit_of_work: UnitOfWork,
    storage: ObjectStorage,
    clickhouse: ClickHouse,
    identities: TenantIdentities,
    context: TenantContext,
    run_id: UUID,
    beat: Beat,
) -> None:
    """The newest stock balances, which the run's policies are compared with (#489), when their own load at commit did
    not leave them there. They are not the run's: a failure is logged and does not hold the run back."""
    try:
        await ingestion.load_newest_balances(unit_of_work, storage, clickhouse, identities, context, beat)
    except (HorizonError, ClickHouseError) as error:
        logger.warning("inventory balances not loaded", extra={"run_id": str(run_id), "reason": type(error).__name__})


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
    """The run's load once more (`project_run`: what is there is not sent again), audited. Of a run whose load was
    already recorded, only missing inventory policies are sent; the event says that it was already loaded."""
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


async def _load(
    clickhouse: ClickHouse,
    identities: TenantIdentities,
    lake: TenantLake,
    tenant: UUID,
    run: RunRecord,
    table: str,
    beat: Beat,
) -> int:
    """Load one of the run's tables, check it, and return its rows."""
    parts = (await lake.table_manifest(lake.layout.forecast_run_table(run.id, table))).parts
    if any(part.sha256 is None for part in parts):
        raise ProjectionMismatch(f"run {run.id}: a {table} part has no checksum to load it by")
    expected = {str(part.sha256): part.rows for part in parts if part.rows}  # an empty part adds nothing
    reader, batch = await identities.reader(tenant), await identities.batch(tenant)
    prefix = lake.layout.forecast_run_table(run.id, table)
    sent = complete(await _counts(clickhouse, reader, run, table), expected, f"run {run.id}")
    into_table = clickhouse.target(table) if table == ERRORS_TABLE else table
    async for part, data in lake.read_part_bytes(prefix, skip=sent):
        if not part.rows:
            continue
        schema = pq.read_schema(pa.BufferReader(pa.py_buffer(data)))  # the footer only
        params: dict[str, Value] = {"run": run.id, "run_date": run.created_at.date(), "source": part.sha256}
        if table == FORECAST_TABLE:
            quantiles = [name for name in schema.names if _QUANTILE.fullmatch(name)]
            params["levels"] = [float(name[1:]) / 100 for name in quantiles]
            into = "period_start, lag, model, forecast, quantile_levels, quantiles"
            values = "period_start, lag, model, forecast, {levels:Array(Float64)}, "
            values += "[" + ", ".join(f"`{name}`" for name in quantiles) + "]::Array(Float64)"
        elif table == ERRORS_TABLE:
            into = values = "errors"
        else:
            into = values = ", ".join(POLICY_VALUES)
        if table == POLICIES_TABLE:  # by item-location, so not by series
            keys, key_values = ", ".join(POLICY_KEYS), ", ".join(f"ifNull(`{key}`, '')" for key in POLICY_KEYS)
        else:
            keys, key_values = f"series_id, {COLUMNS}", f"{SERIES_ID}, {KEY_VALUES}"
        sql = (
            f"INSERT INTO {into_table} (tenant_id, run_id, run_date, source, {keys}, {into}) "  # noqa: S608 - names checked
            f"SELECT {TENANT}, {{run:UUID}}, {{run_date:Date}}, {{source:String}}, {key_values}, {values} "
            f"FROM input('{structure(schema)}') FORMAT Parquet"
        )
        token = f"{tenant}:{run.id}:{part.sha256}"
        await clickhouse.insert(batch, sql, data, params, one_block(part, token))
        beat()
    # Counted as the tenant's reader, so under its row policy, against what the lake says should be there.
    if await _counts(clickhouse, reader, run, table) != expected:
        raise ProjectionMismatch(f"run {run.id}: ClickHouse does not hold the lake's rows")
    return sum(expected.values())


async def _counts(clickhouse: ClickHouse, reader: Credentials, run: RunRecord, table: str) -> dict[str, int]:
    held = f"{table}_all" if table == ERRORS_TABLE else table  # the errors of a run are in one of two tables
    rows = await clickhouse.query(
        reader,
        f"SELECT source, count() AS n FROM {held} WHERE run_id = {{run:UUID}} GROUP BY source",  # noqa: S608 - a constant
        {"run": run.id},
    )
    return {str(row["source"]): int(str(row["n"])) for row in rows}
