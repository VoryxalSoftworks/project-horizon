"""Use cases of demand snapshots: commit a validated batch into a new one (on the worker), and read one."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import aclosing
from datetime import date
from uuid import UUID

import pyarrow as pa
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.canonical.contracts import DEMAND_HISTORY
from horizon.core.ids import uuid7
from horizon.core.lake import LakePrefix, TenantLake
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.ingestion.domain.errors import BatchNotFound, SnapshotNotFound
from horizon.modules.ingestion.domain.mapping import ColumnMapping
from horizon.modules.ingestion.domain.snapshots import (
    DemandSnapshot,
    SnapshotFile,
    by_month,
    months_of,
    outside,
    split_base,
    window_of,
)
from horizon.modules.ingestion.domain.uploads import Batch, BatchStatus
from horizon.modules.ingestion.infrastructure import snapshot_tables, tables

# Merges against the latest snapshot before giving the attempt back to Temporal, which waits and retries.
MERGE_ATTEMPTS = 5
WRITES_AT_ONCE = 8  # months written side by side: a first load has years of them, each a small file
logger = logging.getLogger("horizon.ingestion")


class SnapshotContended(Exception):  # noqa: N818 - a condition to wait for, not a failure
    """Other batches of the grain kept committing first. Temporal retries the activity."""


async def commit_batch(
    unit_of_work: UnitOfWork, storage: ObjectStorage, context: TenantContext, batch_id: UUID, *, actor: Actor
) -> Batch:
    """Merge a validated demand batch into the latest snapshot of its grain, as a new snapshot, and mark the
    batch `committed`. A batch in any other state, or of another dataset, is returned as it is.

    Files are written first, under a snapshot id of this attempt alone, and count for nothing until the
    snapshot's row lists them. The row, its files' list, the batch's state and the audit event are one
    transaction. The database accepts one snapshot per batch and one per version of a grain: an attempt that
    merged into a snapshot that is no longer the latest inserts nothing and merges again.
    """
    async with unit_of_work.transaction(context) as conn:
        batch = await _read_batch(conn, batch_id)
        mapping = ColumnMapping.from_dict(await tables.read_batch_mapping(conn, batch_id))
    if batch.status is not BatchStatus.VALIDATED or batch.dataset != DEMAND_HISTORY.name:
        return batch
    assert mapping.grain is not None  # a fact batch without a grain never validates
    lake = TenantLake(storage, context)
    table = await lake.read_table(lake.layout.raw(batch.dataset, batch.ingest_date, batch.id))
    for _ in range(MERGE_ATTEMPTS):
        async with unit_of_work.transaction(context) as conn:
            batch = await _read_batch(conn, batch_id)
            base = await snapshot_tables.latest_snapshot(conn, mapping.grain)
        if batch.status is not BatchStatus.VALIDATED:  # another attempt committed it
            return batch
        snapshot_id = uuid7()
        files, replaced = await merge(lake, lake.layout.curated(batch.dataset, snapshot_id), batch_id, table, base)
        async with unit_of_work.transaction(context) as conn:
            if not await snapshot_tables.insert_snapshot(
                conn,
                context.tenant_id,
                snapshot_id=snapshot_id,
                grain=mapping.grain,
                batch_id=batch_id,
                base=base,
                window=window_of(table),
                rows_replaced=replaced,
                contract_version=batch.contract_version,
                files=files,
            ):
                continue
            await tables.mark_committed(conn, batch_id)
            rows = sum(file.file.rows for file in files)
            details: dict[str, str | int | None] = {"batch_id": str(batch_id), "rows": rows, "rows_replaced": replaced}
            await record(
                conn, context.tenant_id, actor, "snapshot.created", target=("snapshot", snapshot_id), details=details
            )
            batch = await _read_batch(conn, batch_id)
        logger.info("batch committed", extra={"batch_id": str(batch_id), "snapshot_id": str(snapshot_id), "rows": rows})
        return batch
    raise SnapshotContended("other batches of the grain committed first")


async def _read_batch(conn: AsyncConnection, batch_id: UUID) -> Batch:
    batch = await tables.read_batch(conn, batch_id)
    if batch is None:
        raise BatchNotFound("no such batch")
    return batch


async def get_snapshot(unit_of_work: UnitOfWork, context: TenantContext, snapshot_id: UUID) -> DemandSnapshot:
    async with unit_of_work.transaction(context) as conn:
        snapshot = await snapshot_tables.read_snapshot(conn, snapshot_id)
    if snapshot is None:
        raise SnapshotNotFound("no such demand snapshot")
    return snapshot


async def read_snapshot(
    storage: ObjectStorage, context: TenantContext, snapshot: DemandSnapshot
) -> AsyncIterator[pa.Table]:
    """The snapshot's rows, in the canonical shape of `demand_history`, one file at a time, months in order.
    Fails when a file is not the one the snapshot lists, so a run never reads changed data."""
    async for table in TenantLake(storage, context).read_files([file.file for file in snapshot.files]):
        yield table


async def merge(
    lake: TenantLake, prefix: LakePrefix, batch_id: UUID, table: pa.Table, base: DemandSnapshot | None
) -> tuple[tuple[SnapshotFile, ...], int]:
    """Write the months the batch touches; returns the new snapshot's files and how many rows it replaced."""
    window = window_of(table)
    split = split_base(() if base is None else base.files, window)
    replaced = sum(file.file.rows for file in split.replaced)
    kept: list[pa.Table] = []
    sources: dict[date, set[UUID]] = {}
    mixed = iter(split.mixed)
    async with aclosing(lake.read_files([file.file for file in split.mixed])) as old:
        async for earlier in old:
            file = next(mixed)
            assert window is not None  # without a window nothing is mixed
            rows = outside(earlier, window)
            replaced += earlier.num_rows - rows.num_rows
            if rows.num_rows:
                kept.append(rows)
                sources.setdefault(file.month, set()).update(file.batch_ids)
    touched = months_of(table)
    merged = pa.concat_tables([table, *kept]) if kept else table
    files = list(split.shared)
    months = await asyncio.to_thread(by_month, merged)
    for start in range(0, len(months), WRITES_AT_ONCE):
        group = months[start : start + WRITES_AT_ONCE]
        writes = [lake.write_parts(prefix, month.isoformat()[:7], rows) for month, rows in group]
        for (month, _), parts in zip(group, await asyncio.gather(*writes), strict=True):
            batch_ids = sources.get(month, set()) | ({batch_id} if month in touched else set())
            files += [SnapshotFile(month, part, tuple(sorted(batch_ids))) for part in parts]
    return tuple(sorted(files, key=lambda file: (file.month, file.file.key))), replaced
