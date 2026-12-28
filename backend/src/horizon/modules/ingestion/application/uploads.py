"""Use cases on the API side: issue an upload URL, save a mapping, start inspection and ingestion.

Every function takes the caller's `TenantContext`, which only a verified credential may produce (ADR-0016),
and works through RLS-bound transactions, so it reaches the caller's tenant's rows and lake prefix only.
The file's bytes never pass through here: the tenant sends them to the lake with the pre-signed URL.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.canonical.contracts import CONTRACTS
from horizon.core.http.pagination import PageParams
from horizon.core.ids import uuid7
from horizon.core.lake import TenantLake
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.ingestion.application.master_data import with_waiting_for
from horizon.modules.ingestion.application.source_mappings import job_of
from horizon.modules.ingestion.domain.errors import (
    AlreadyIngested,
    BatchNotFound,
    InvalidMapping,
    MappingNotFound,
    UploadNotFound,
    UploadNotReady,
)
from horizon.modules.ingestion.domain.mapping import ColumnMapping, check_mapping
from horizon.modules.ingestion.domain.source_mappings import Job
from horizon.modules.ingestion.domain.uploads import (
    CONTENT_TYPE_OF,
    UPLOAD_URL_TTL,
    Batch,
    BatchSource,
    BatchStatus,
    FileFormat,
    Run,
    Upload,
    UploadStatus,
    check_upload,
    format_of,
    stored_name,
)
from horizon.modules.ingestion.infrastructure import tables


class WorkflowStarter(Protocol):
    """Starts the module's workflows for a tenant (workflows/starter.py), one workflow id per attempt. Starting an
    attempt that already runs or ran starts nothing and says how it went."""

    async def start_inspection(self, context: TenantContext, upload_id: UUID, attempt: int) -> Run: ...

    async def start_staging(self, context: TenantContext, upload_id: UUID, batch_id: UUID, attempt: int) -> Run: ...


async def _start_or_resume(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    start: Callable[[int], Awaitable[Run]],
    next_attempt: Callable[[AsyncConnection, int], Awaitable[int | None]],
    attempt: int,
) -> None:
    """Start the current attempt; when it already ended without a result, take the next one and start it. Of two
    concurrent requests only one takes the next attempt; the other starts the same id, which runs once."""
    if await start(attempt) is not Run.ENDED:
        return
    async with unit_of_work.transaction(context) as conn:
        current = await next_attempt(conn, attempt)
    if current is not None and current > attempt:  # None: the row got its result meanwhile
        await start(current)


@dataclass(frozen=True, slots=True)
class UploadTicket:
    """Where and how to send the file: one PUT to `url` with exactly `headers`, before `expires_at`."""

    upload_id: UUID
    url: str
    headers: Mapping[str, str]
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class SavedMapping:
    id: UUID
    version: int
    mapping: ColumnMapping


@dataclass(frozen=True, slots=True)
class AgentJob:
    """What a Bridge Agent says its file is of."""

    agent_id: UUID
    job: Job


async def request_upload(
    unit_of_work: UnitOfWork,
    storage: ObjectStorage,
    context: TenantContext,
    *,
    filename: str,
    content_type: str,
    size: int,
    max_bytes: int,
    actor: Actor,
) -> UploadTicket:
    """Record an upload and return a write-once URL for exactly `size` bytes of `content_type` (CSV or XLSX).

    Signed with the API's lake credentials, which may write `uploads/` and nothing else; the object is named
    `source.<ext>`, never after the tenant's file name.
    """
    async with unit_of_work.transaction(context) as conn:
        return await request_upload_in(
            conn,
            storage,
            context,
            filename=filename,
            content_type=content_type,
            size=size,
            max_bytes=max_bytes,
            actor=actor,
        )


async def request_upload_in(
    connection: AsyncConnection,
    storage: ObjectStorage,
    context: TenantContext,
    *,
    filename: str,
    content_type: str,
    size: int,
    max_bytes: int,
    actor: Actor,
) -> UploadTicket:
    """`request_upload` in the caller's tenant transaction: an idempotent HTTP create records its key in it."""
    fmt = format_of(content_type)
    check_upload(filename, size, max_bytes)
    upload_id = uuid7()
    key, put = TenantLake(storage, context).presign_upload(
        upload_id, stored_name(fmt), content_type=CONTENT_TYPE_OF[fmt], size=size, expires=UPLOAD_URL_TTL
    )
    await record_request(connection, context, upload_id, filename=filename, fmt=fmt, size=size, key=key, actor=actor)
    return UploadTicket(upload_id=upload_id, url=put.url, headers=put.headers, expires_at=put.expires_at)


async def record_request(
    connection: AsyncConnection,
    context: TenantContext,
    upload_id: UUID,
    *,
    filename: str,
    fmt: FileFormat,
    size: int,
    key: str,
    actor: Actor,
    part_size: int | None = None,
) -> None:
    """The row and the audit event of an upload that was asked for. `filename` and `size` are checked already."""
    await tables.insert_upload(
        connection,
        context.tenant_id,
        upload_id,
        filename=filename.strip(),
        fmt=fmt,
        size=size,
        key=key,
        part_size=part_size,
    )
    await record(
        connection,
        context.tenant_id,
        actor,
        "upload.requested",
        target=("upload", upload_id),
        details={"file_format": fmt.value, "size": size},
    )


async def complete_upload(
    unit_of_work: UnitOfWork, starter: WorkflowStarter, context: TenantContext, upload_id: UUID
) -> Upload:
    """The tenant says the file is sent: start inspecting it (size, type, checksum, header). Idempotent; asking
    again after an inspection that ended without a result (it ran out of retries) resumes it once."""
    upload = await get_upload(unit_of_work, context, upload_id)
    if upload.status is UploadStatus.AWAITING_FILE:
        await _start_or_resume(
            unit_of_work,
            context,
            lambda attempt: starter.start_inspection(context, upload_id, attempt),
            lambda conn, seen: tables.next_upload_attempt(conn, upload_id, seen),
            upload.run_attempt,
        )
    return upload


async def get_upload(unit_of_work: UnitOfWork, context: TenantContext, upload_id: UUID) -> Upload:
    async with unit_of_work.transaction(context) as conn:
        upload = await tables.read_upload(conn, upload_id)
    if upload is None:
        raise UploadNotFound("no such upload")
    return upload


async def list_uploads(
    unit_of_work: UnitOfWork, context: TenantContext, page: PageParams
) -> tuple[list[Upload], str | None]:
    """One page of the tenant's uploads, newest first, each with the batch it was ingested as."""
    async with unit_of_work.transaction(context) as conn:
        return await tables.list_uploads(conn, page)


async def save_mapping(
    unit_of_work: UnitOfWork, context: TenantContext, upload_id: UUID, mapping: ColumnMapping, *, actor: Actor
) -> SavedMapping:
    """Save `mapping` for the inspected upload's header, so files with the same columns reuse it. Saving for a
    dataset and header that already have one replaces it at the next version."""
    upload = await _inspected(unit_of_work, context, upload_id)
    assert upload.header is not None and upload.header_signature is not None
    check_mapping(mapping, upload.header)
    async with unit_of_work.transaction(context) as conn:
        mapping_id, version, changed = await tables.upsert_mapping(
            conn,
            context.tenant_id,
            dataset=mapping.dataset,
            header_signature=upload.header_signature,
            mapping=mapping.as_dict(),
        )
        if changed:
            await record(
                conn,
                context.tenant_id,
                actor,
                "mapping.saved",
                target=("mapping", mapping_id),
                details={"dataset": mapping.dataset, "version": version},
            )
    return SavedMapping(id=mapping_id, version=version, mapping=mapping)


async def find_mapping(
    unit_of_work: UnitOfWork, context: TenantContext, upload_id: UUID, dataset: str
) -> SavedMapping | None:
    """The tenant's saved mapping for the inspected upload's columns and `dataset`, if any: the mapping screen
    starts from it, and `start_ingestion` uses it when no mapping is named."""
    upload = await _inspected(unit_of_work, context, upload_id)
    assert upload.header_signature is not None
    async with unit_of_work.transaction(context) as conn:
        found = await tables.find_mapping(conn, dataset=dataset, header_signature=upload.header_signature)
    if found is None:
        return None
    mapping_id, content, version = found
    return SavedMapping(id=mapping_id, version=version, mapping=ColumnMapping.from_dict(content))


async def start_ingestion(
    unit_of_work: UnitOfWork,
    starter: WorkflowStarter,
    context: TenantContext,
    upload_id: UUID,
    *,
    dataset: str,
    mapping_id: UUID | None = None,
    actor: Actor,
    job: AgentJob | None = None,
) -> Batch:
    """Stage the inspected upload as a batch of `dataset`, with the named mapping or, by default, the one saved
    for its columns. With `job`, the file is what a Bridge Agent read for an approved source mapping: that says how its
    columns map, and the batch covers the window that the job declares (#507). Idempotent per upload: asking again
    returns the upload's batch and nothing runs twice; asking for another dataset, mapping or window raises
    `AlreadyIngested`."""
    upload = await _inspected(unit_of_work, context, upload_id)
    assert upload.header is not None
    contract = CONTRACTS.get(dataset)
    if contract is None:
        raise InvalidMapping("unknown dataset")
    source = None
    async with unit_of_work.transaction(context) as conn:
        earlier = None if upload.batch is None else await tables.read_batch(conn, upload.batch.id)
        if earlier is not None and _asks_again(earlier, dataset, mapping_id, job):
            # Whatever happened to the mapping since: the batch was accepted, and may still wait for its start.
            return await _run_staging(unit_of_work, starter, context, earlier)
        if job is not None:
            approved = await job_of(conn, job.agent_id, dataset, job.job)
            # Version 1 always: nothing changes the column mapping of a version.
            content: Mapping[str, object] = approved.column_mapping.as_dict()
            mapping_id, version = approved.column_mapping_id, 1
            source = approved.source
        elif mapping_id is None:
            found = await tables.find_mapping(conn, dataset=dataset, header_signature=upload.header_signature or "")
            if found is None:
                raise MappingNotFound("no mapping is saved for this dataset and these columns")
            mapping_id, content, version = found
        else:
            named = await tables.read_mapping(conn, mapping_id)
            if named is None or named[0] != dataset:
                raise MappingNotFound("no such mapping for this dataset")
            _, content, version = named
        check_mapping(ColumnMapping.from_dict(content), upload.header)
        batch, created = await tables.insert_batch(
            conn,
            context.tenant_id,
            upload_id=upload_id,
            dataset=dataset,
            contract_version=contract.version,
            mapping_id=mapping_id,
            mapping_version=version,
            mapping=content,
            ingest_date=datetime.now(UTC).date(),
            source=source,
        )
        if created:
            await record(
                conn,
                context.tenant_id,
                actor,
                "batch.created",
                target=("batch", batch.id),
                details={
                    "upload_id": str(upload_id),
                    "dataset": dataset,
                    "mapping_id": str(mapping_id),
                    "mapping_version": version,
                    **_source_details(source),
                },
            )
    if (batch.dataset, batch.mapping_id, batch.source) != (dataset, mapping_id, source):
        raise AlreadyIngested("the upload is already ingested as another dataset, with another mapping or window")
    return await _run_staging(unit_of_work, starter, context, batch)


def _asks_again(batch: Batch, dataset: str, mapping_id: UUID | None, job: AgentJob | None) -> bool:
    """The request is the one that made the batch. Without a job, the mapping must be named: the one saved for the
    file's columns may have changed."""
    if batch.dataset != dataset:
        return False
    if job is None:
        return mapping_id == batch.mapping_id
    return batch.source == BatchSource(job.job.mapping_id, job.job.version, job.job.window)


async def _run_staging(
    unit_of_work: UnitOfWork, starter: WorkflowStarter, context: TenantContext, batch: Batch
) -> Batch:
    """Start the batch's stage workflow. Also restarts a start that failed after the batch was recorded, and resumes a
    workflow that ended without a result (it ran out of retries) from the batch's state."""
    if batch.status in _STAGE_WAITING:
        await _start_or_resume(
            unit_of_work,
            context,
            lambda attempt: starter.start_staging(context, batch.upload_id, batch.id, attempt),
            lambda conn, seen: tables.next_batch_attempt(conn, batch.id, seen),
            batch.run_attempt,
        )
    return batch


_STAGE_WAITING = frozenset({BatchStatus.STAGING, BatchStatus.STAGED, BatchStatus.VALIDATED})


def _source_details(source: BatchSource | None) -> dict[str, str | int]:
    if source is None:
        return {}
    details: dict[str, str | int] = {"source_mapping_id": str(source.mapping_id), "source_version": source.version}
    if source.window is not None:
        details |= {"window_first": source.window.first.isoformat(), "window_last": source.window.last.isoformat()}
    return details


async def get_batch(unit_of_work: UnitOfWork, context: TenantContext, batch_id: UUID) -> Batch:
    async with unit_of_work.transaction(context) as conn:
        batch = await tables.read_batch(conn, batch_id)
        if batch is None:
            raise BatchNotFound("no such batch")
        return await with_waiting_for(conn, batch)


async def _inspected(unit_of_work: UnitOfWork, context: TenantContext, upload_id: UUID) -> Upload:
    upload = await get_upload(unit_of_work, context, upload_id)
    if upload.status is not UploadStatus.INSPECTED:
        raise UploadNotReady(f"the upload is {upload.status.value}")
    return upload
