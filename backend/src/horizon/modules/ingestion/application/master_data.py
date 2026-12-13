"""Commit a validated master data batch into the catalog (on the worker), as a full load of its dataset."""

from __future__ import annotations

import logging

from horizon.core.lake import TenantLake
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor
from horizon.modules.catalog.api import lock_master_data_in, replace_master_data_in
from horizon.modules.ingestion.application.quality import read_existing_batch
from horizon.modules.ingestion.domain.uploads import Batch, BatchStatus
from horizon.modules.ingestion.infrastructure import tables

logger = logging.getLogger("horizon.ingestion")


async def commit_master_batch(
    unit_of_work: UnitOfWork, storage: ObjectStorage, context: TenantContext, batch: Batch, *, actor: Actor
) -> Batch:
    """Load `batch`, a validated batch of items, locations, customers or channels, and mark it `committed`.

    The lock on the dataset, the batch's state, the catalog's rows with their history and the audit event are one
    transaction: of two loads one applies after the other, and a retry that finds the batch committed does
    nothing."""
    lake = TenantLake(storage, context)
    rows = await lake.read_table(lake.layout.raw(batch.dataset, batch.ingest_date, batch.id))
    async with unit_of_work.transaction(context) as conn:
        await lock_master_data_in(conn, context, batch.dataset)
        found = await read_existing_batch(conn, batch.id)
        if found.status is not BatchStatus.VALIDATED:  # another attempt committed it
            return found
        await replace_master_data_in(conn, context, batch.dataset, rows, batch_id=batch.id, actor=actor)
        await tables.mark_committed(conn, batch.id)  # last: `finished_at` is after the versions it made
        found = await read_existing_batch(conn, batch.id)
    logger.info("batch committed", extra={"batch_id": str(batch.id), "dataset": batch.dataset})
    return found
