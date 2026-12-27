"""Commit a validated batch (on the worker), and read the demand and inventory snapshots."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, aclosing, asynccontextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import date
from uuid import UUID

import pyarrow as pa

from horizon.core.canonical.contracts import MASTER_DATASETS, FactShape, Grain
from horizon.core.http.pagination import PageParams
from horizon.core.ids import uuid7
from horizon.core.lake import PART_ROWS, LakePrefix, TenantLake
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.catalog.api import HIERARCHY_DATASETS, find_missing_codes
from horizon.modules.ingestion.application.master_data import (
    add_missing,
    codes_of,
    commit_hierarchy_batch,
    commit_master_batch,
)
from horizon.modules.ingestion.application.quality import read_existing_batch
from horizon.modules.ingestion.domain.errors import InventorySnapshotNotFound, SnapshotNotFound
from horizon.modules.ingestion.domain.mapping import ColumnMapping
from horizon.modules.ingestion.domain.snapshots import (
    DatedVersion,
    DemandSnapshot,
    InventorySnapshot,
    Merged,
    PieceCutter,
    Snapshot,
    SnapshotFile,
    SnapshotVersion,
    by_month,
    edges_of,
    is_inside,
    is_outside,
    outside,
    rows_in,
    window_of,
)
from horizon.modules.ingestion.domain.uploads import Batch, BatchStatus
from horizon.modules.ingestion.domain.window import Window
from horizon.modules.ingestion.infrastructure import snapshot_tables, tables
from horizon.modules.ingestion.infrastructure.pieces import Spill, is_large
from horizon.modules.ingestion.infrastructure.scratch import scratch

# Merges before giving the attempt back to Temporal, which waits and retries. A merge is done again only when
# another batch changed the months at the edges of this one's window meanwhile.
MERGE_ATTEMPTS = 5
WRITES_AT_ONCE = 8  # months written side by side: a first load has years of them, each a small file
logger = logging.getLogger("horizon.ingestion")


class SnapshotContended(Exception):  # noqa: N818 - a condition to wait for, not a failure
    """Other batches kept changing the same months first. Temporal retries the activity."""


async def commit_batch(
    unit_of_work: UnitOfWork, storage: ObjectStorage, context: TenantContext, batch_id: UUID, *, actor: Actor
) -> Batch:
    """Commit a validated batch and mark it `committed`: a fact batch into a new snapshot, a master data batch
    into the catalog, a hierarchy batch with the newest validated batches of the other two hierarchy datasets. A
    batch in any other state is returned as it is.

    A fact batch is merged into the latest snapshot of its dataset and grain, as a new snapshot.

    Files are written first, under a snapshot id that no other merge uses, and count for nothing until the
    snapshot's row lists them. The row, its files' list, the batch's state and the audit event are one
    transaction, under a lock on the grain, so each snapshot builds on the one before it. When another batch
    committed during the merge, the files already written still serve, unless it changed the months they came from.

    When the tenant's unknown codes are a warning at commit time, the same transaction adds a placeholder to
    master data for each code of the grain's keys that master data lacks (02-data-platform §2.2).
    """
    async with unit_of_work.transaction(context) as conn:
        batch = await read_existing_batch(conn, batch_id)
        store = snapshot_tables.STORES.get(batch.dataset)
        master = batch.dataset in {contract.name for contract in MASTER_DATASETS}
        if batch.status is not BatchStatus.VALIDATED or (store is None and not master):
            return batch
    if batch.dataset in HIERARCHY_DATASETS:
        return await commit_hierarchy_batch(unit_of_work, storage, context, batch, actor=actor)
    if store is None:
        return await commit_master_batch(unit_of_work, storage, context, batch, actor=actor)
    async with unit_of_work.transaction(context) as conn:
        mapping = ColumnMapping.from_dict(await tables.read_batch_mapping(conn, batch_id))
        assert mapping.grain is not None  # a fact batch without a grain never validates
        base: Snapshot | None = await snapshot_tables.latest_snapshot(conn, store, mapping.grain)
    lake = TenantLake(storage, context)
    raw = lake.layout.raw(batch.dataset, batch.ingest_date, batch.id)
    keys = sorted(mapping.grain.keys)
    if is_large(await lake.table_manifest(raw)):
        codes = await _codes_in_parts(lake, raw, keys)
        opened: AbstractAsyncContextManager[BatchRows] = batch_in_pieces(lake, raw, store.fact)
    else:
        table = await lake.read_table(raw)
        codes = {key: codes_of(table, key) for key in keys}
        opened = nullcontext(await whole_batch(table, store.fact))
        del table
    # The codes of the grain's keys that master data lacks, found before any lock: the commit transaction, which
    # holds the grain, only checks these candidates again (02-data-platform §2.2).
    candidates = await find_missing_codes(unit_of_work, context, codes)
    async with opened as rows:
        if batch.window is not None:  # what the sender says it read, whatever rows were left there
            rows = replace(rows, window=batch.window)
        return await _commit_rows(
            unit_of_work, context, batch, store, mapping.grain, base, rows, candidates, lake, actor
        )


async def _codes_in_parts(lake: TenantLake, raw: LakePrefix, keys: Sequence[str]) -> dict[str, list[str]]:
    codes: dict[str, set[str]] = {key: set() for key in keys}
    async with aclosing(lake.read_parts(raw)) as parts:
        async for part in parts:
            for key in keys:
                codes[key].update(await asyncio.to_thread(codes_of, part, key))
    return {key: sorted(found) for key, found in codes.items()}


async def _commit_rows(  # noqa: PLR0913 - the parts of one commit
    unit_of_work: UnitOfWork,
    context: TenantContext,
    batch: Batch,
    store: snapshot_tables.SnapshotStore[DemandSnapshot] | snapshot_tables.SnapshotStore[InventorySnapshot],
    grain: Grain,
    base: Snapshot | None,
    batch_rows: BatchRows,
    candidates: Mapping[str, list[str]],
    lake: TenantLake,
    actor: Actor,
) -> Batch:
    """Merge the batch's rows into `base`, and again while other batches change the same months first."""
    batch_id = batch.id
    for _ in range(MERGE_ATTEMPTS):
        snapshot_id = uuid7()
        prefix = lake.layout.curated(batch.dataset, snapshot_id)
        merged = await merge(lake, prefix, batch_id, batch_rows, () if base is None else base.files, store.fact)
        async with unit_of_work.transaction(context) as conn:
            await snapshot_tables.lock_grain(conn, store, context.tenant_id, grain)
            batch = await read_existing_batch(conn, batch_id)
            if batch.status is not BatchStatus.VALIDATED:  # another attempt committed it
                return batch
            base = await snapshot_tables.latest_snapshot(conn, store, grain)
            before = () if base is None else base.files
            if not merged.fits(before):
                continue
            files, replaced = merged.onto(before)
            placeholders = await add_missing(conn, context, candidates, batch_id=batch_id)
            await snapshot_tables.insert_snapshot(
                conn,
                store,
                context.tenant_id,
                snapshot_id=snapshot_id,
                grain=grain,
                batch_id=batch_id,
                base=base,
                window=merged.window,
                rows_replaced=replaced,
                contract_version=batch.contract_version,
                files=files,
            )
            await tables.mark_committed(conn, batch_id)
            rows = rows_in(files)
            details: dict[str, str | int | None] = {"batch_id": str(batch_id), "rows": rows, "rows_replaced": replaced}
            details |= {f"placeholders_{dataset}": count for dataset, count in placeholders.items()}
            await record(
                conn, context.tenant_id, actor, "snapshot.created", target=("snapshot", snapshot_id), details=details
            )
            batch = await read_existing_batch(conn, batch_id)
        logger.info("batch committed", extra={"batch_id": str(batch_id), "snapshot_id": str(snapshot_id), "rows": rows})
        return batch
    raise SnapshotContended("other batches changed the same months first")


async def get_snapshot(unit_of_work: UnitOfWork, context: TenantContext, snapshot_id: UUID) -> DemandSnapshot:
    async with unit_of_work.transaction(context) as conn:
        snapshot = await snapshot_tables.read_snapshot(conn, snapshot_tables.DEMAND, snapshot_id)
    if snapshot is None:
        raise SnapshotNotFound("no such demand snapshot")
    return snapshot


async def demand_snapshot_of(unit_of_work: UnitOfWork, context: TenantContext, batch_id: UUID) -> DemandSnapshot | None:
    """The demand snapshot the batch made; None for a batch of another dataset, or not committed."""
    async with unit_of_work.transaction(context) as conn:
        batch = await read_existing_batch(conn, batch_id)
        if batch.dataset != snapshot_tables.DEMAND.contract.name or batch.snapshot_id is None:
            return None
        return await snapshot_tables.read_snapshot(conn, snapshot_tables.DEMAND, batch.snapshot_id)


async def inventory_snapshot_of(
    unit_of_work: UnitOfWork, context: TenantContext, batch_id: UUID
) -> InventorySnapshot | None:
    """The inventory snapshot the batch made; None for a batch of another dataset, or not committed."""
    async with unit_of_work.transaction(context) as conn:
        batch = await read_existing_batch(conn, batch_id)
        if batch.dataset != snapshot_tables.INVENTORY.contract.name or batch.snapshot_id is None:
            return None
        return await snapshot_tables.read_snapshot(conn, snapshot_tables.INVENTORY, batch.snapshot_id)


async def list_demand_snapshots(unit_of_work: UnitOfWork, context: TenantContext) -> list[SnapshotVersion]:
    """Every demand snapshot the tenant has, of every grain."""
    async with unit_of_work.transaction(context) as conn:
        return await snapshot_tables.list_versions(conn, snapshot_tables.DEMAND)


async def latest_demand_snapshot(
    unit_of_work: UnitOfWork, context: TenantContext, grain: Grain
) -> DemandSnapshot | None:
    """The newest demand snapshot of `grain`, or None before the first one."""
    async with unit_of_work.transaction(context) as conn:
        return await snapshot_tables.latest_snapshot(conn, snapshot_tables.DEMAND, grain)


async def list_inventory_snapshots(
    unit_of_work: UnitOfWork, context: TenantContext, page: PageParams
) -> tuple[list[DatedVersion], str | None]:
    """One page of the tenant's inventory snapshots, of every grain, newest first."""
    async with unit_of_work.transaction(context) as conn:
        return await snapshot_tables.page_versions(conn, snapshot_tables.INVENTORY, page)


async def latest_inventory_snapshot(
    unit_of_work: UnitOfWork, context: TenantContext, grain: Grain
) -> InventorySnapshot | None:
    """The newest inventory snapshot of `grain`, or None before the first one."""
    async with unit_of_work.transaction(context) as conn:
        return await snapshot_tables.latest_snapshot(conn, snapshot_tables.INVENTORY, grain)


async def get_inventory_snapshot(
    unit_of_work: UnitOfWork, context: TenantContext, snapshot_id: UUID
) -> InventorySnapshot:
    async with unit_of_work.transaction(context) as conn:
        snapshot = await snapshot_tables.read_snapshot(conn, snapshot_tables.INVENTORY, snapshot_id)
    if snapshot is None:
        raise InventorySnapshotNotFound("no such inventory snapshot")
    return snapshot


async def read_snapshot(storage: ObjectStorage, context: TenantContext, snapshot: Snapshot) -> AsyncGenerator[pa.Table]:
    """The snapshot's rows, in the canonical shape of its dataset, one file at a time, months in order.
    Fails when a file is not the one the snapshot lists, so a run never reads changed data."""
    files = [file.file for file in snapshot.files]
    async with aclosing(TenantLake(storage, context).read_files(files)) as tables_:
        async for table in tables_:
            yield table


Months = list[tuple[date, str, pa.Table]]  # rows of a month, and what tells their files from others of the month


@dataclass(frozen=True, slots=True)
class BatchRows:
    """The rows of a batch, for its merge: the periods it replaces, the rows of each month, and the rows themselves, a
    few months at a time and in order. `groups` starts again each time it is called. The window is that of the rows, or
    a wider one that the batch declares: then `months` may lack months of the window."""

    window: Window | None
    months: Mapping[date, int]
    groups: Callable[[], AsyncGenerator[Months]]

    @property
    def rows(self) -> int:
        return sum(self.months.values())


async def whole_batch(table: pa.Table, fact: FactShape) -> BatchRows:
    window = await asyncio.to_thread(window_of, table, fact)
    months = await asyncio.to_thread(by_month, table, fact)

    async def groups() -> AsyncGenerator[Months]:
        yield [(month, "", rows) for month, rows in months]

    return BatchRows(window, {month: rows.num_rows for month, rows in months}, groups)


@asynccontextmanager
async def batch_in_pieces(lake: TenantLake, raw: LakePrefix, fact: FactShape) -> AsyncIterator[BatchRows]:
    """The rows of the staged table `raw`, sorted by month and series without holding it: it is read twice, once to
    count its months and choose where to cut, and once to spread its rows over pieces of about `PART_ROWS` on disk. A
    month that fits one part is never cut. Memory holds two parts, or one piece."""
    cutter = PieceCutter(fact, PART_ROWS, (await lake.table_manifest(raw)).rows)
    async with aclosing(lake.read_parts(raw)) as parts:
        async for part in parts:
            await asyncio.to_thread(cutter.count, part)
    cutter.cut()
    with scratch() as directory:
        spill = Spill(directory)
        async with aclosing(lake.read_parts(raw)) as parts:
            async for part in parts:
                await asyncio.to_thread(lambda rows: spill.add(cutter.pieces(rows), rows), part)

        async def groups() -> AsyncGenerator[Months]:
            for piece in spill.pieces:
                months = await asyncio.to_thread(lambda number: by_month(spill.read(number), fact), piece)
                yield [(month, f"-s{piece:05d}" if cutter.is_cut(month) else "", rows) for month, rows in months]

        yield BatchRows(cutter.window, cutter.months, groups)


async def merge(
    lake: TenantLake,
    prefix: LakePrefix,
    batch_id: UUID,
    batch: BatchRows,
    base: Sequence[SnapshotFile],
    fact: FactShape,
) -> Merged:
    """Write the months of the batch's window. Holds a group of the batch's months and about two parts of earlier rows
    in memory, however large those months are."""
    window = batch.window
    edges = edges_of(base, window)
    if window is None:
        return Merged(None, 0, (), ())
    kept: dict[date, tuple[list[pa.Table], set[UUID]]] = {}  # earlier rows that go into one file with the batch's
    files: list[SnapshotFile] = []
    for month in sorted({file.month for file in edges}):
        old = [file for file in edges if file.month == month and not is_inside(file.periods, window)]
        if rows_in(old) + batch.months.get(month, 0) <= PART_ROWS:
            tables_, batch_ids = kept.setdefault(month, ([], set()))
            async for file, rows in _outside(lake, old, window, fact):
                if rows.num_rows:
                    tables_.append(rows)
                    batch_ids.update(file.batch_ids)
            continue
        files += [file for file in old if is_outside(file.periods, window)]
        cut = [file for file in old if not is_outside(file.periods, window)]
        async for file, rows in _outside(lake, cut, window, fact):
            if rows.num_rows == file.file.rows:  # rows on both sides of the window, none in it
                files.append(file)
            else:
                name = f"{month.isoformat()[:7]}-kept{len(files)}"
                files += await _write(lake, prefix, name, month, rows, set(file.batch_ids), fact)

    async def write(month: date, suffix: str, rows: pa.Table) -> list[SnapshotFile]:
        earlier, batch_ids = kept.get(month, ([], set[UUID]()))
        if earlier:
            ((_, rows),) = await asyncio.to_thread(by_month, pa.concat_tables([*earlier, rows]), fact)
        name = month.isoformat()[:7] + suffix
        return await _write(lake, prefix, name, month, rows, {batch_id, *batch_ids}, fact)

    async with aclosing(batch.groups()) as groups:
        async for group in groups:
            for start in range(0, len(group), WRITES_AT_ONCE):
                for written in await asyncio.gather(*(write(*one) for one in group[start : start + WRITES_AT_ONCE])):
                    files += written
    for month, (earlier, batch_ids) in kept.items():
        if earlier and month not in batch.months:  # an edge month of a declared window, where the batch has no row
            ((_, rows),) = await asyncio.to_thread(by_month, pa.concat_tables(earlier), fact)
            files += await _write(lake, prefix, month.isoformat()[:7], month, rows, batch_ids, fact)
    return Merged(window, batch.rows, edges, tuple(files))


async def _outside(
    lake: TenantLake, files: Sequence[SnapshotFile], window: Window, fact: FactShape
) -> AsyncGenerator[tuple[SnapshotFile, pa.Table]]:
    """Each file with its rows that the window does not replace."""
    listed = iter(files)
    async with aclosing(lake.read_files([file.file for file in files])) as earlier:
        async for rows in earlier:
            yield next(listed), await asyncio.to_thread(outside, rows, window, fact)


async def _write(
    lake: TenantLake,
    prefix: LakePrefix,
    name: str,
    month: date,
    rows: pa.Table,
    batch_ids: set[UUID],
    fact: FactShape,
) -> list[SnapshotFile]:
    periods = await asyncio.to_thread(window_of, rows, fact)
    if periods is None:
        return []
    written = await lake.write_parts(prefix, name, rows)
    # The parts of a month share its first and last period: each is a range of series, not of time.
    return [SnapshotFile(month, periods, file, tuple(sorted(batch_ids))) for file in written]
