"""The snapshot tables of each fact dataset (migrations 20261212_1900_demand_snapshots and
20261212_2300_inventory_and_master_history), inside a tenant transaction. Nothing updates or deletes their rows: the
runtimes hold no such privilege."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from typing import cast
from uuid import UUID

from sqlalchemy import ARRAY, BigInteger, Column, Date, DateTime, Integer, RowMapping, Table, Text, Uuid, select, text
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.canonical.contracts import (
    DEMAND_HISTORY,
    INVENTORY_SNAPSHOT,
    Bucket,
    DatasetContract,
    FactShape,
    Grain,
)
from horizon.core.lake_files import LakeFile
from horizon.modules.ingestion.domain.snapshots import (
    DemandSnapshot,
    InventorySnapshot,
    Snapshot,
    SnapshotFile,
    Window,
    rows_in,
)
from horizon.modules.ingestion.infrastructure.tables import metadata


def _snapshots(name: str) -> Table:
    return Table(
        name,
        metadata,
        Column("tenant_id", Uuid, primary_key=True),
        Column("id", Uuid, primary_key=True),
        Column("grain", JSONB, nullable=False),
        Column("version", Integer, nullable=False),
        Column("batch_id", Uuid, nullable=False),
        Column("base_id", Uuid),
        Column("window_first", Date),
        Column("window_last", Date),
        Column("rows", BigInteger, nullable=False),
        Column("rows_replaced", BigInteger, nullable=False),
        Column("contract_version", Integer, nullable=False),
        Column("created_at", DateTime(timezone=True), nullable=False),
    )


def _files(name: str) -> Table:
    return Table(
        name,
        metadata,
        Column("tenant_id", Uuid, primary_key=True),
        Column("snapshot_id", Uuid, primary_key=True),
        Column("position", Integer, primary_key=True),
        Column("month", Date, nullable=False),
        Column("first_period", Date, nullable=False),
        Column("last_period", Date, nullable=False),
        Column("object_key", Text, nullable=False),
        Column("rows", BigInteger, nullable=False),
        Column("bytes", BigInteger, nullable=False),
        Column("sha256", Text, nullable=False),
        Column("batch_ids", ARRAY(Uuid), nullable=False),
    )


@dataclass(frozen=True, slots=True)
class SnapshotStore[S: Snapshot]:
    """Where the snapshots of one fact dataset are, and what they are."""

    contract: DatasetContract
    snapshots: Table
    files: Table
    kind: type[S]

    @property
    def fact(self) -> FactShape:
        assert self.contract.fact is not None
        return self.contract.fact


DEMAND = SnapshotStore(DEMAND_HISTORY, _snapshots("demand_snapshots"), _files("demand_snapshot_files"), DemandSnapshot)
INVENTORY = SnapshotStore(
    INVENTORY_SNAPSHOT, _snapshots("inventory_snapshots"), _files("inventory_snapshot_files"), InventorySnapshot
)
STORES: dict[str, SnapshotStore[DemandSnapshot] | SnapshotStore[InventorySnapshot]] = {
    store.contract.name: store for store in (DEMAND, INVENTORY)
}


async def lock_grain[S: Snapshot](
    conn: AsyncConnection, store: SnapshotStore[S], tenant_id: UUID, grain: Grain
) -> None:
    """Let one transaction at a time add a snapshot to the grain, until this one ends. Without it the unique
    version would still keep the history in one line, by failing every commit but one."""
    key = f"ingestion.{store.snapshots.name}:{tenant_id}:{grain.bucket}:{','.join(sorted(grain.keys))}"
    await conn.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})


async def insert_snapshot[S: Snapshot](
    conn: AsyncConnection,
    store: SnapshotStore[S],
    tenant_id: UUID,
    *,
    snapshot_id: UUID,
    grain: Grain,
    batch_id: UUID,
    base: Snapshot | None,
    window: Window | None,
    rows_replaced: int,
    contract_version: int,
    files: tuple[SnapshotFile, ...],
) -> None:
    """Insert the version after `base` and its files. Call it under `lock_grain`, with the `base` read under it."""
    await conn.execute(
        insert(store.snapshots).values(
            tenant_id=tenant_id,
            id=snapshot_id,
            grain=_grain_json(grain),
            version=1 if base is None else base.version + 1,
            batch_id=batch_id,
            base_id=None if base is None else base.id,
            window_first=None if window is None else window.first,
            window_last=None if window is None else window.last,
            rows=rows_in(files),
            rows_replaced=rows_replaced,
            contract_version=contract_version,
        )
    )
    if files:
        await conn.execute(
            insert(store.files),
            [
                {
                    "tenant_id": tenant_id,
                    "snapshot_id": snapshot_id,
                    "position": position,
                    "month": file.month,
                    "first_period": file.periods.first,
                    "last_period": file.periods.last,
                    "object_key": file.file.key,
                    "rows": file.file.rows,
                    "bytes": file.file.bytes,
                    "sha256": file.file.sha256,
                    "batch_ids": list(file.batch_ids),
                }
                for position, file in enumerate(files)
            ],
        )


async def latest_snapshot[S: Snapshot](conn: AsyncConnection, store: SnapshotStore[S], grain: Grain) -> S | None:
    table = store.snapshots
    query = select(table).where(table.c.grain == _grain_json(grain)).order_by(table.c.version.desc()).limit(1)
    row = (await conn.execute(query)).mappings().first()
    return None if row is None else await _with_files(conn, store, row)


async def read_snapshot[S: Snapshot](conn: AsyncConnection, store: SnapshotStore[S], snapshot_id: UUID) -> S | None:
    query = select(store.snapshots).where(store.snapshots.c.id == snapshot_id)
    row = (await conn.execute(query)).mappings().first()
    return None if row is None else await _with_files(conn, store, row)


async def _with_files[S: Snapshot](conn: AsyncConnection, store: SnapshotStore[S], row: RowMapping) -> S:
    files = store.files
    found = await conn.execute(select(files).where(files.c.snapshot_id == row["id"]).order_by(files.c.position))
    grain: Mapping[str, object] = row["grain"]
    first: date | None = row["window_first"]
    return store.kind(
        id=row["id"],
        grain=Grain(frozenset(cast(list[str], grain["keys"])), cast(Bucket, grain["bucket"])),
        version=row["version"],
        batch_id=row["batch_id"],
        base_id=row["base_id"],
        window=None if first is None else Window(first, row["window_last"]),
        rows=row["rows"],
        rows_replaced=row["rows_replaced"],
        contract_version=row["contract_version"],
        created_at=row["created_at"],
        files=tuple(
            SnapshotFile(
                month=file["month"],
                periods=Window(file["first_period"], file["last_period"]),
                file=LakeFile(file["object_key"], file["rows"], file["bytes"], file["sha256"]),
                batch_ids=tuple(file["batch_ids"]),
            )
            for file in found.mappings()
        ),
    )


def _grain_json(grain: Grain) -> dict[str, object]:
    """One form per grain, so the database compares grains by value."""
    return {"keys": sorted(grain.keys), "bucket": grain.bucket}
