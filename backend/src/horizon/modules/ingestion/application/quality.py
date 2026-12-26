"""Use cases of data quality: check a staged batch (on the worker) and read its report (through the API).

The check decides the batch: `validated`, or `quarantined` when a finding blocks. The verdict and the report
are written in one transaction and once, so a retried or a repeated attempt changes nothing.
"""

from __future__ import annotations

import asyncio
import logging
from uuid import UUID

import pyarrow as pa
import pyarrow.compute as pc
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.canonical.contracts import CONTRACTS, DatasetContract, Grain
from horizon.core.http.pagination import PageParams
from horizon.core.lake import TenantLake
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.catalog import api as catalog
from horizon.modules.ingestion.domain.errors import BatchNotFound, ReportNotFound
from horizon.modules.ingestion.domain.history import BatchProfile, history_start
from horizon.modules.ingestion.domain.mapping import ColumnMapping
from horizon.modules.ingestion.domain.quality import SeriesCounts, Severity, assess
from horizon.modules.ingestion.domain.uploads import Batch, BatchStatus
from horizon.modules.ingestion.infrastructure import history_tables, quality_tables, tables
from horizon.modules.ingestion.infrastructure.quality_tables import StoredReport

logger = logging.getLogger("horizon.ingestion")


async def validate_batch(
    unit_of_work: UnitOfWork, storage: ObjectStorage, context: TenantContext, batch_id: UUID, *, actor: Actor
) -> Batch:
    """Check the batch's table in `raw/`, store its report and move it on from `staged`. A batch in any other
    state (failed, or already checked) is returned as it is."""
    async with unit_of_work.transaction(context) as conn:
        batch = await tables.read_batch(conn, batch_id)
        if batch is None:
            raise BatchNotFound("no such batch")
        mapping = ColumnMapping.from_dict(await tables.read_batch_mapping(conn, batch_id))
    if batch.status is not BatchStatus.STAGED:
        return batch
    lake = TenantLake(storage, context)
    table = await lake.read_table(lake.layout.raw(batch.dataset, batch.ingest_date, batch.id))
    contract = CONTRACTS[batch.dataset]
    known = None
    if contract.fact is not None or contract.references:
        known = await catalog.read_known_codes(unit_of_work, context)
    severity, earlier = await _context(unit_of_work, context, table, contract, mapping.grain)
    report = await asyncio.to_thread(
        assess,
        table,
        contract,
        mapping.grain,
        today=batch.ingest_date,
        known_codes=known,
        unknown_code_severity=severity,
        earlier=earlier,
    )
    del table
    status = BatchStatus.QUARANTINED if report.blocked else BatchStatus.VALIDATED
    async with unit_of_work.transaction(context) as conn:
        # First, since it takes the batch's row lock: of two attempts at once, one writes the report.
        if await tables.mark_checked(conn, batch_id, status):
            await quality_tables.insert_report(conn, context.tenant_id, batch_id, mapping.grain, report)
            if report.profile is not None:
                await history_tables.insert_profile(
                    conn, context.tenant_id, batch_id, batch.dataset, mapping.grain, report.profile
                )
            action = "batch.quarantined" if report.blocked else "batch.validated"
            count = {"findings": len(report.findings)}
            await record(conn, context.tenant_id, actor, action, target=("batch", batch_id), details=count)
        checked = await tables.read_batch(conn, batch_id)
    assert checked is not None
    logger.info(
        "batch checked",
        extra={"batch_id": str(batch_id), "status": checked.status.value, "findings": len(report.findings)},
    )
    return checked


async def _context(
    unit_of_work: UnitOfWork, context: TenantContext, table: pa.Table, contract: DatasetContract, grain: Grain | None
) -> tuple[Severity, list[BatchProfile]]:
    """The tenant's severity of unknown codes, and the committed batches the table is compared with."""
    if contract.fact is not None and grain is None:  # quarantined as undeclared; nothing to compare
        return Severity.WARNING, []
    since = None
    if contract.fact is not None and grain is not None and table.num_rows:
        first = pc.min(table.column(contract.fact.period)).as_py()
        since = history_start(first, grain.bucket)
    async with unit_of_work.transaction(context) as conn:
        severity = await history_tables.read_severity(conn)
        return severity, await history_tables.read_history(conn, contract.name, grain, since=since)


async def get_severity(unit_of_work: UnitOfWork, context: TenantContext) -> Severity:
    async with unit_of_work.transaction(context) as conn:
        return await history_tables.read_severity(conn)


async def set_severity(unit_of_work: UnitOfWork, context: TenantContext, severity: Severity, *, actor: Actor) -> None:
    """How unknown codes count from the next check on. Setting what is set records nothing."""
    if severity is Severity.INFO:
        raise ValueError("unknown codes warn or block")
    async with unit_of_work.transaction(context) as conn:
        if await history_tables.write_severity(conn, context.tenant_id, severity):
            details = {"referential_integrity": severity.value}
            target = ("tenant", context.tenant_id)
            await record(conn, context.tenant_id, actor, "dq_settings.changed", target=target, details=details)


async def read_existing_batch(conn: AsyncConnection, batch_id: UUID) -> Batch:
    batch = await tables.read_batch(conn, batch_id)
    if batch is None:
        raise BatchNotFound("no such batch")
    return batch


async def get_report(unit_of_work: UnitOfWork, context: TenantContext, batch_id: UUID) -> tuple[Batch, StoredReport]:
    async with unit_of_work.transaction(context) as conn:
        batch = await tables.read_batch(conn, batch_id)
        report = None if batch is None else await quality_tables.read_report(conn, batch_id)
    if batch is None or report is None:
        raise _no_report(batch)
    return batch, report


async def list_series(
    unit_of_work: UnitOfWork, context: TenantContext, batch_id: UUID, page: PageParams
) -> tuple[list[SeriesCounts], str | None]:
    """One page of the report's counts per series, the most missing periods first."""
    async with unit_of_work.transaction(context) as conn:
        series, cursor = await quality_tables.read_series(conn, batch_id, page)
        if not series and await quality_tables.read_report(conn, batch_id) is None:  # nothing, or nothing yet?
            raise _no_report(await tables.read_batch(conn, batch_id))
    return series, cursor


def _no_report(batch: Batch | None) -> BatchNotFound | ReportNotFound:
    if batch is None:
        return BatchNotFound("no such batch")
    return ReportNotFound(f"the batch is {batch.status.value}; a report exists once it is checked")
