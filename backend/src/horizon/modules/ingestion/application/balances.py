"""Stock balances in the serving store (issue #489, 02-data-platform §4): of each inventory snapshot, the rows of its
last day, which a run's inventory policies are compared with.

A batch replaces every row of the days it covers (§2.4), so the last day is the whole picture: an item-location that is
not in it has no balance, and an older one of it is never taken for today's.

The load is that of the demand history (`application.serving`): each file is one insert of one block, the tenant's
reader counts the rows of each file before and after, and the snapshot is listed (`inventory_balance_snapshots`) once
all of them are there. Only the files that reach the last day are read, one at a time.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime
from uuid import UUID

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from horizon.core.clickhouse import ClickHouse, Credentials, TenantIdentities, Value
from horizon.core.clickhouse_loads import TENANT, ProjectionMismatch, one_block, structure
from horizon.core.lake import TenantLake
from horizon.core.outbox import write_event
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.ingestion.domain.snapshots import InventorySnapshot, SnapshotVersion, newest_of_each_grain
from horizon.modules.ingestion.events import BALANCES_LOADED_TOPIC
from horizon.modules.ingestion.infrastructure import snapshot_tables

_EVENTS = uuid.UUID("5c9e2b74-1f3a-4d68-8b07-e4a6d1c35f92")  # namespace of the ids of these events
_COLUMNS = "snapshot_date, item_code, location_code, on_hand, in_transit, allocated, blocked, on_order"


async def list_inventory_versions(unit_of_work: UnitOfWork, context: TenantContext) -> list[SnapshotVersion]:
    """Every inventory snapshot the tenant has, of every grain."""
    async with unit_of_work.transaction(context) as conn:
        return await snapshot_tables.list_versions(conn, snapshot_tables.INVENTORY)


async def has_inventory(unit_of_work: UnitOfWork, context: TenantContext) -> bool:
    """Whether the tenant has stock balances, of any grain."""
    async with unit_of_work.transaction(context) as conn:
        return await snapshot_tables.has_versions(conn, snapshot_tables.INVENTORY)


async def load_balances(
    storage: ObjectStorage,
    clickhouse: ClickHouse,
    identities: TenantIdentities,
    context: TenantContext,
    snapshot: InventorySnapshot,
    beat: Callable[[], None] = lambda: None,
) -> int:
    """Load the balances of the snapshot's last day, check them, list the snapshot, and return their number. One that
    is listed is not loaded again (0), nor is one without rows. Raises `ProjectionMismatch` when the rows differ from
    the lake's."""
    files = [file for file in snapshot.files if file.file.rows]
    reader, batch = await identities.reader(context.tenant_id), await identities.batch(context.tenant_id)
    if not files or await _listed(clickhouse, reader, snapshot.id):
        return 0
    last = max(file.periods.last for file in files)
    held = await _counts(clickhouse, reader, snapshot.id)
    expected: dict[str, int] = {}
    today = datetime.now(UTC).date().isoformat()  # the table remembers a token after its rows were deleted
    wanted = list({file.file.sha256: file.file for file in files if file.periods.last == last}.values())
    async for file, data in TenantLake(storage, context).read_file_bytes(wanted):
        schema, rows = await asyncio.to_thread(_rows_of, data, last)
        beat()
        if not rows:
            continue
        expected[file.sha256] = rows
        if file.sha256 in held:
            continue
        sql = (  # names are constants or checked (structure); every value is a parameter
            f"INSERT INTO inventory_balances (tenant_id, snapshot_id, source, {_COLUMNS}) "  # noqa: S608
            f"SELECT {TENANT}, {{snapshot:UUID}}, {{source:String}}, {_selected(schema)} "
            f"FROM input('{structure(schema)}') WHERE snapshot_date = {{day:Date}} FORMAT Parquet"
        )
        token = f"{context.tenant_id}:{snapshot.id}:{file.sha256}:{today}"
        params: dict[str, Value] = {"snapshot": snapshot.id, "source": file.sha256, "day": last}
        await clickhouse.insert(batch, sql, data, params, one_block(file, token))
        beat()
    if await _counts(clickhouse, reader, snapshot.id) != expected:
        raise ProjectionMismatch(f"inventory snapshot {snapshot.id}: ClickHouse does not hold the lake's rows")
    await clickhouse.execute(
        batch,
        "INSERT INTO inventory_balance_snapshots (tenant_id, snapshot_id, snapshot_date, bucket, created_at) "  # noqa: S608
        f"SELECT {TENANT}, {{snapshot:UUID}}, {{day:Date}}, {{bucket:String}}, "
        "fromUnixTimestamp64Micro({created:Int64}, 'UTC') SETTINGS insert_deduplicate = 0",
        {
            "snapshot": snapshot.id,
            "day": last,
            "bucket": snapshot.grain.bucket,
            "created": int(snapshot.created_at.timestamp() * 1_000_000),
        },
    )
    return sum(expected.values())


async def tell_balances(unit_of_work: UnitOfWork, context: TenantContext, snapshot: InventorySnapshot) -> None:
    """Write the event that ClickHouse lists the snapshot's balances: after `load_balances`, also when it had nothing
    to load, since the attempt before may have stopped between the two. Once per snapshot, for as long as the outbox
    keeps the event."""
    days = [file.periods.last for file in snapshot.files if file.file.rows]
    if not days:
        return
    payload = {"snapshot_id": str(snapshot.id), "last_day": max(days).isoformat()}
    async with unit_of_work.transaction(context) as conn:
        await write_event(conn, context, uuid.uuid5(_EVENTS, str(snapshot.id)), BALANCES_LOADED_TOPIC, payload)


async def load_newest_balances(
    unit_of_work: UnitOfWork,
    storage: ObjectStorage,
    clickhouse: ClickHouse,
    identities: TenantIdentities,
    context: TenantContext,
    beat: Callable[[], None] = lambda: None,
) -> int:
    """Load the newest inventory snapshot of each grain where it is missing: one committed before balances had a
    projection, or whose load failed. Returns the rows loaded."""
    versions = await list_inventory_versions(unit_of_work, context)
    loaded = 0
    for version in newest_of_each_grain(versions):
        async with unit_of_work.transaction(context) as conn:
            snapshot = await snapshot_tables.read_snapshot(conn, snapshot_tables.INVENTORY, version.id)
        if snapshot is not None:  # None: retention removed it meanwhile
            loaded += await load_balances(storage, clickhouse, identities, context, snapshot, beat)
            await tell_balances(unit_of_work, context, snapshot)
    return loaded


def _rows_of(data: memoryview, day: date) -> tuple[pa.Schema, int]:
    """The file's schema, and how many of its rows are of `day`: only that column is decoded."""
    file = pq.ParquetFile(pa.BufferReader(pa.py_buffer(data)))
    days = file.read(columns=["snapshot_date"]).column("snapshot_date")
    return file.schema_arrow, days.filter(pc.equal(days, pa.scalar(day, pa.date32()))).length()


def _selected(schema: pa.Schema) -> str:
    """The columns, with null for one that the contract got after the file was written."""
    names = _COLUMNS.split(", ")
    return ", ".join(name if name in schema.names else f"NULL AS {name}" for name in names)


async def _listed(clickhouse: ClickHouse, reader: Credentials, snapshot_id: UUID) -> bool:
    sql = "SELECT 1 AS found FROM inventory_balance_snapshots WHERE snapshot_id = {snapshot:UUID} LIMIT 1"
    return bool(await clickhouse.query(reader, sql, {"snapshot": snapshot_id}))


async def _counts(clickhouse: ClickHouse, reader: Credentials, snapshot_id: UUID) -> dict[str, int]:
    """The balances ClickHouse holds of each file, counted as the tenant's reader, so under its row policy."""
    rows = await clickhouse.query(
        reader,
        "SELECT source, count() AS n FROM inventory_balances WHERE snapshot_id = {snapshot:UUID} GROUP BY source",
        {"snapshot": snapshot_id},
    )
    return {str(row["source"]): int(str(row["n"])) for row in rows}
