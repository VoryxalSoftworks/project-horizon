"""The snapshot tables of each fact dataset (migrations 20261212_1900_demand_snapshots and
20261212_2300_inventory_and_master_history), inside a tenant transaction. Nothing updates their rows, and only the
retention function deletes them: the runtimes hold no such privilege."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import cast
from uuid import UUID

from sqlalchemy import (
    ARRAY,
    BigInteger,
    Column,
    Date,
    DateTime,
    Integer,
    RowMapping,
    Table,
    Text,
    Uuid,
    func,
    select,
    text,
)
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
from horizon.core.http.pagination import PageParams, paginate, query_digest
from horizon.core.lake_files import LakeFile
from horizon.modules.ingestion.domain.snapshots import (
    DatedVersion,
    DemandSnapshot,
    InventorySnapshot,
    Snapshot,
    SnapshotFile,
    SnapshotVersion,
    rows_in,
)
from horizon.modules.ingestion.domain.window import Window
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

    @property
    def noun(self) -> str:
        """One of its snapshots in the audit log: `demand_snapshot` or `inventory_snapshot`."""
        return self.snapshots.name.removesuffix("s")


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


async def list_versions[S: Snapshot](conn: AsyncConnection, store: SnapshotStore[S]) -> list[SnapshotVersion]:
    """Every snapshot of the tenant (RLS), of every grain."""
    table = store.snapshots
    found = await conn.execute(select(table.c.id, table.c.grain, table.c.version, table.c.created_at))
    return [SnapshotVersion(row.id, _grain(row.grain), row.version, row.created_at) for row in found]


async def has_versions[S: Snapshot](conn: AsyncConnection, store: SnapshotStore[S]) -> bool:
    """Whether the tenant (RLS) has a snapshot, of any grain."""
    return (await conn.execute(select(store.snapshots.c.id).limit(1))).first() is not None


async def page_versions[S: Snapshot](
    conn: AsyncConnection, store: SnapshotStore[S], page: PageParams
) -> tuple[list[DatedVersion], str | None]:
    """One page of the tenant's snapshots (RLS), of every grain, newest first: their ids are ordered by time."""
    table, files = store.snapshots, store.files
    of_snapshot = (files.c.tenant_id == table.c.tenant_id, files.c.snapshot_id == table.c.id)
    query = select(
        table.c.id,
        table.c.grain,
        table.c.version,
        table.c.created_at,
        select(func.min(files.c.first_period)).where(*of_snapshot).scalar_subquery().label("first"),
        select(func.max(files.c.last_period)).where(*of_snapshot).scalar_subquery().label("last"),
    )
    rows, cursor = await paginate(
        conn, query, [table.c.id], page, query_id=query_digest(store.snapshots.name), descending=True
    )
    found = [
        DatedVersion(
            row.id,
            _grain(row.grain),
            row.version,
            row.created_at,
            None if row.first is None else Window(row.first, row.last),
        )
        for row in rows
    ]
    return found, cursor


async def read_snapshot[S: Snapshot](conn: AsyncConnection, store: SnapshotStore[S], snapshot_id: UUID) -> S | None:
    query = select(store.snapshots).where(store.snapshots.c.id == snapshot_id)
    row = (await conn.execute(query)).mappings().first()
    return None if row is None else await _with_files(conn, store, row)


async def _with_files[S: Snapshot](conn: AsyncConnection, store: SnapshotStore[S], row: RowMapping) -> S:
    files = store.files
    found = await conn.execute(select(files).where(files.c.snapshot_id == row["id"]).order_by(files.c.position))
    first: date | None = row["window_first"]
    return store.kind(
        id=row["id"],
        grain=_grain(row["grain"]),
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


def _grain(stored: Mapping[str, object]) -> Grain:
    return Grain(frozenset(cast(list[str], stored["keys"])), cast(Bucket, stored["bucket"]))


def _grain_json(grain: Grain) -> dict[str, object]:
    """One form per grain, so the database compares grains by value."""
    return {"keys": sorted(grain.keys), "bucket": grain.bucket}


# ---- retention (02-data-platform §6, migrations 20261216_1200_snapshot_retention and
# 20261222_1500_inventory_snapshot_retention) ------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class RemovedSnapshot:
    """A snapshot the retention removed, and its files that no remaining snapshot lists."""

    snapshot_id: UUID
    version: int
    keys: tuple[str, ...]


async def remove_old_snapshots[S: Snapshot](
    conn: AsyncConnection, store: SnapshotStore[S], grain: Grain, *, keep: int, max_removed: int
) -> list[RemovedSnapshot]:
    """Remove the grain's versions older than the newest `keep` that nothing references, at most `max_removed`,
    through the store's own database function (the runtime roles cannot delete snapshot rows). The function takes
    the lock of `lock_grain` itself."""
    found = await conn.execute(
        text(
            "SELECT snapshot_id, version, object_keys "  # noqa: S608 - a table of STORES, not input
            f"FROM ingestion.remove_{store.snapshots.name}(CAST(:grain AS jsonb), :keep, :max_removed)"
        ),
        {"grain": json.dumps(_grain_json(grain)), "keep": keep, "max_removed": max_removed},
    )
    return [RemovedSnapshot(row.snapshot_id, row.version, tuple(row.object_keys)) for row in found]


async def existing_snapshot_ids[S: Snapshot](
    conn: AsyncConnection, store: SnapshotStore[S], tenant_id: UUID, ids: Sequence[UUID]
) -> set[UUID]:
    """Which of `ids` are snapshots of the store."""
    if not ids:
        return set()
    table = store.snapshots
    query = select(table.c.id).where(table.c.tenant_id == tenant_id, table.c.id.in_(ids))
    return {row[0] for row in await conn.execute(query)}


async def listed_keys[S: Snapshot](
    conn: AsyncConnection, store: SnapshotStore[S], tenant_id: UUID, keys: Sequence[str]
) -> set[str]:
    """Which of `keys` a snapshot of the store lists."""
    if not keys:
        return set()
    table = store.files
    query = select(table.c.object_key).where(table.c.tenant_id == tenant_id, table.c.object_key.in_(keys)).distinct()
    return {row[0] for row in await conn.execute(query)}


async def claim_sweep(
    conn: AsyncConnection, tenant_id: UUID, now: datetime, every: timedelta, lease: timedelta
) -> bool:
    """True when the tenant's lake was not swept within `every`. The claim lasts `lease`: a sweep that fails is
    taken again after it, and one that ends records itself with `end_sweep`."""
    claimed = await conn.execute(
        text(
            "INSERT INTO ingestion.retention_sweeps (tenant_id, swept_at) VALUES (:tenant_id, :leased) "
            "ON CONFLICT (tenant_id) DO UPDATE SET swept_at = EXCLUDED.swept_at "
            "WHERE retention_sweeps.swept_at <= :since "
            "RETURNING true"
        ),
        {"tenant_id": tenant_id, "leased": now - every + lease, "since": now - every},
    )
    return claimed.scalar() is not None


async def end_sweep(conn: AsyncConnection, tenant_id: UUID, swept_at: datetime) -> None:
    """Record the tenant's sweep as done at `swept_at`; an earlier time lets the next commit sweep again."""
    await conn.execute(
        text("UPDATE ingestion.retention_sweeps SET swept_at = :at WHERE tenant_id = :tenant_id"),
        {"tenant_id": tenant_id, "at": swept_at},
    )
