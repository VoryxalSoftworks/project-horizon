"""Use cases of data readiness (02-data-platform §2.6): collect a new snapshot's numbers (on the worker) and
score the tenant's data (through the API)."""

from __future__ import annotations

import asyncio
import logging
from contextlib import aclosing
from dataclasses import dataclass
from datetime import date
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.catalog import api as catalog
from horizon.modules.ingestion.application.snapshots import read_snapshot
from horizon.modules.ingestion.domain.errors import BatchNotFound
from horizon.modules.ingestion.domain.readiness import Readiness, SnapshotProfiler, score
from horizon.modules.ingestion.infrastructure import history_tables, snapshot_tables, tables
from horizon.modules.ingestion.infrastructure.history_tables import SnapshotReadiness

logger = logging.getLogger("horizon.ingestion")


@dataclass(frozen=True, slots=True)
class GrainReadiness:
    """The score of one line of demand snapshots, from its newest profiled one."""

    snapshot: SnapshotReadiness
    readiness: Readiness


async def profile_snapshot(
    unit_of_work: UnitOfWork, storage: ObjectStorage, context: TenantContext, batch_id: UUID
) -> None:
    """Collect the numbers of the demand snapshot the batch made, one file at a time, and store them once.
    A batch that made none, of inventory or master data, has nothing to collect."""
    async with unit_of_work.transaction(context) as conn:
        batch = await tables.read_batch(conn, batch_id)
        if batch is None:
            raise BatchNotFound("no such batch")
        demand = batch.dataset == snapshot_tables.DEMAND.contract.name
        if not demand or batch.snapshot_id is None or await history_tables.has_readiness(conn, batch.snapshot_id):
            return
        snapshot = await snapshot_tables.read_snapshot(conn, snapshot_tables.DEMAND, batch.snapshot_id)
    assert snapshot is not None
    profiler = SnapshotProfiler(snapshot.grain)
    async with aclosing(read_snapshot(storage, context, snapshot)) as files:
        async for table in files:
            await asyncio.to_thread(profiler.add, table)
    codes = await catalog.read_known_codes(unit_of_work, context, active_only=True)
    stats = await asyncio.to_thread(profiler.finish, codes["item_code"])
    async with unit_of_work.transaction(context) as conn:
        await history_tables.insert_readiness(conn, context.tenant_id, snapshot.id, stats)
    logger.info("snapshot profiled", extra={"snapshot_id": str(snapshot.id), "series": stats.series})


async def series_count(connection: AsyncConnection, snapshot_id: UUID) -> int | None:
    """How many series the tenant's demand snapshot has; None while nobody counted them: `profile_snapshot` does, after
    the commit."""
    return await history_tables.read_series_count(connection, snapshot_id)


async def get_readiness(unit_of_work: UnitOfWork, context: TenantContext, *, today: date) -> list[GrainReadiness]:
    """Every grain the tenant has demand history at, the one committed last first: that one's score is the
    tenant's. Empty until a snapshot is profiled."""
    async with unit_of_work.transaction(context) as conn:
        snapshots = await history_tables.latest_readiness(conn)
    return [GrainReadiness(one, score(one.stats, one.grain.bucket, today)) for one in snapshots]
