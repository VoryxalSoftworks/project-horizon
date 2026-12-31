"""Commit validated master data batches into the catalog (on the worker): an entity, item-location or unit conversion
batch as a full load of its dataset, or failed when the catalog refuses a row, and hierarchy batches as one set of
levels, nodes and leaves."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import replace
from uuid import UUID

import pyarrow as pa
import pyarrow.compute as pc
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.canonical.contracts import CONTRACTS, ITEM_LOCATIONS, UNIT_CONVERSIONS
from horizon.core.lake import TenantLake
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.catalog.api import (
    HIERARCHY_DATASETS,
    add_placeholders_in,
    find_missing_codes,
    lock_hierarchies_in,
    lock_master_data_in,
    refused_attributes,
    replace_hierarchies_in,
    replace_item_locations_in,
    replace_master_data_in,
    replace_unit_conversions_in,
)
from horizon.modules.ingestion.application.quality import read_existing_batch
from horizon.modules.ingestion.domain.quality import Severity
from horizon.modules.ingestion.domain.uploads import Batch, BatchStatus
from horizon.modules.ingestion.infrastructure import history_tables, tables

logger = logging.getLogger("horizon.ingestion")
_VERSIONED = {  # datasets that are one table of versions, and name codes of others
    ITEM_LOCATIONS.name: replace_item_locations_in,
    UNIT_CONVERSIONS.name: replace_unit_conversions_in,
}


async def codes_missing(
    unit_of_work: UnitOfWork, context: TenantContext, table: pa.Table, keys: Iterable[str]
) -> dict[str, list[str]]:
    """The codes of `table`, by key column, that master data lacks: candidates for `add_missing`, found before any
    lock (02-data-platform §2.2)."""
    return await find_missing_codes(unit_of_work, context, {key: codes_of(table, key) for key in keys})


def codes_of(table: pa.Table, key: str) -> list[str]:
    return [str(code) for code in pc.unique(table.column(key)).drop_null().to_pylist()]


async def add_missing(
    conn: AsyncConnection, context: TenantContext, candidates: Mapping[str, list[str]], *, batch_id: UUID
) -> dict[str, int]:
    """Placeholders for the candidates that master data still lacks, when the tenant's unknown codes are a warning as
    of this commit. Returns how many each dataset got."""
    if not candidates or await history_tables.read_severity(conn) is not Severity.WARNING:
        return {}
    return await add_placeholders_in(conn, context, candidates, batch_id=batch_id)


async def commit_master_batch(
    unit_of_work: UnitOfWork, storage: ObjectStorage, context: TenantContext, batch: Batch, *, actor: Actor
) -> Batch:
    """Load `batch`, a validated batch of items, locations, customers, channels, item-locations or unit conversions, and
    mark it `committed`. A batch with a row the catalog refuses is marked `failed` with why, in counts and row numbers,
    and changes nothing.

    The lock on the dataset, the batch's state, the catalog's rows with their history and the audit event are one
    transaction: of two loads one applies after the other, and a retry that finds the batch committed does
    nothing."""
    lake = TenantLake(storage, context)
    rows = await lake.read_table(lake.layout.raw(batch.dataset, batch.ingest_date, batch.id))
    refused = refused_attributes(rows)
    if refused.rows:
        return await _refuse(unit_of_work, context, batch, refused.rows, refused.first_rows, actor=actor)
    candidates = await codes_missing(unit_of_work, context, rows, CONTRACTS[batch.dataset].references)
    async with unit_of_work.transaction(context) as conn:
        await lock_master_data_in(conn, context, batch.dataset)
        found = await read_existing_batch(conn, batch.id)
        if found.status is not BatchStatus.VALIDATED:  # another attempt committed it
            return found
        if (replace_versions := _VERSIONED.get(batch.dataset)) is not None:
            placeholders = await add_missing(conn, context, candidates, batch_id=batch.id)
            await replace_versions(conn, context, rows, batch_id=batch.id, placeholders=placeholders, actor=actor)
        else:
            await replace_master_data_in(conn, context, batch.dataset, rows, batch_id=batch.id, actor=actor)
        await tables.mark_committed(conn, batch.id)  # last: `finished_at` is after the versions it made
        found = await read_existing_batch(conn, batch.id)
    logger.info("batch committed", extra={"batch_id": str(batch.id), "dataset": batch.dataset})
    return found


async def _refuse(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    batch: Batch,
    rows: int,
    first_rows: tuple[int, ...],
    *,
    actor: Actor,
) -> Batch:
    """Mark `batch` failed because of its `attributes`: the problem says how many rows and which, never a value."""
    problem = {"rule": "attributes", "column": "attributes", "rows": rows, "first_rows": list(first_rows)}
    async with unit_of_work.transaction(context) as conn:
        if await tables.mark_failed(conn, batch.id, [problem], from_status=BatchStatus.VALIDATED):
            target = ("batch", batch.id)
            await record(conn, context.tenant_id, actor, "batch.failed", target=target, details={"problems": 1})
        found = await read_existing_batch(conn, batch.id)
    logger.info("batch refused by the catalog", extra={"batch_id": str(batch.id), "dataset": batch.dataset})
    return found


SET_ATTEMPTS = 3  # rounds of choosing a set again because a newer batch validated while the files were read


async def commit_hierarchy_batch(
    unit_of_work: UnitOfWork, storage: ObjectStorage, context: TenantContext, batch: Batch, *, actor: Actor
) -> Batch:
    """Load the tenant's newest validated levels, nodes and leaves batches together, and mark the three
    `committed`. Without one of the three nothing changes, and the batch says which it is `waiting_for`.

    The files are read first. The lock on the hierarchies, the check that the same three are still the newest
    validated ones, the new versions, the batches' state and the audit event are one transaction: of two loads one
    applies after the other, and a retry that finds the batch committed does nothing."""
    lake = TenantLake(storage, context)
    for _ in range(SET_ATTEMPTS):
        async with unit_of_work.transaction(context) as conn:
            found = await read_existing_batch(conn, batch.id)
            chosen = await tables.latest_validated(conn, HIERARCHY_DATASETS)
        if found.status is not BatchStatus.VALIDATED or len(chosen) < len(HIERARCHY_DATASETS):
            return _waiting(found, chosen)
        rows = {
            name: await lake.read_table(lake.layout.raw(name, chosen[name].ingest_date, chosen[name].id))
            for name in HIERARCHY_DATASETS
        }
        async with unit_of_work.transaction(context) as conn:
            await lock_hierarchies_in(conn, context)
            if _ids(await tables.latest_validated(conn, HIERARCHY_DATASETS)) != _ids(chosen):
                continue  # committed by another attempt, or a newer file validated: choose again
            ids = _ids(chosen)
            await replace_hierarchies_in(conn, context, rows, batch_ids=ids, batch_id=batch.id, actor=actor)
            for batch_id in ids.values():
                await tables.mark_committed(conn, batch_id)  # last: `finished_at` is after the versions it made
            found = await read_existing_batch(conn, batch.id)
        logger.info("hierarchy batches committed", extra={"batch_id": str(batch.id)})
        return found
    # Newer files kept validating while these were read: fail, so that Temporal tries again later.
    raise RuntimeError("hierarchy batches kept changing while the set was read")


async def with_waiting_for(conn: AsyncConnection, batch: Batch) -> Batch:
    """`batch` with the hierarchy datasets it waits for, when it is a validated hierarchy batch."""
    if batch.dataset not in HIERARCHY_DATASETS or batch.status is not BatchStatus.VALIDATED:
        return batch
    return _waiting(batch, await tables.latest_validated(conn, HIERARCHY_DATASETS))


def _waiting(batch: Batch, validated: dict[str, Batch]) -> Batch:
    if batch.dataset not in HIERARCHY_DATASETS or batch.status is not BatchStatus.VALIDATED:
        return batch
    return replace(batch, waiting_for=tuple(name for name in HIERARCHY_DATASETS if name not in validated))


def _ids(batches: dict[str, Batch]) -> dict[str, UUID]:
    return {name: found.id for name, found in batches.items()}
