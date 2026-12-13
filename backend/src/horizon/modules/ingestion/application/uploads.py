"""Use cases on the API side: issue an upload URL, save a mapping, start inspection and ingestion.

Every function takes the caller's `TenantContext`, which only a verified credential may produce (ADR-0016),
and works through RLS-bound transactions, so it reaches the caller's tenant's rows and lake prefix only.
The file's bytes never pass through here: the tenant sends them to the lake with the pre-signed URL.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.canonical.contracts import CONTRACTS
from horizon.core.ids import uuid7
from horizon.core.lake import TenantLake
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.ingestion.application.master_data import with_waiting_for
from horizon.modules.ingestion.domain.errors import (
    AlreadyIngested,
    BatchNotFound,
    InvalidMapping,
    MappingNotFound,
    UploadNotFound,
    UploadNotReady,
)
from horizon.modules.ingestion.domain.mapping import ColumnMapping, check_mapping
from horizon.modules.ingestion.domain.uploads import (
    CONTENT_TYPE_OF,
    UPLOAD_URL_TTL,
    Batch,
    BatchStatus,
    Upload,
    UploadStatus,
    check_upload,
    format_of,
    stored_name,
)
from horizon.modules.ingestion.infrastructure import tables


class WorkflowStarter(Protocol):
    """Starts the module's workflows for a tenant (workflows/starter.py). Starting one that already runs or ran
    for the same upload does nothing."""

    async def start_inspection(self, context: TenantContext, upload_id: UUID) -> None: ...

    async def start_staging(self, context: TenantContext, upload_id: UUID, batch_id: UUID) -> None: ...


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
    name = check_upload(filename, size, max_bytes)
    upload_id = uuid7()
    key, put = TenantLake(storage, context).presign_upload(
        upload_id, stored_name(fmt), content_type=CONTENT_TYPE_OF[fmt], size=size, expires=UPLOAD_URL_TTL
    )
    await tables.insert_upload(connection, context.tenant_id, upload_id, filename=name, fmt=fmt, size=size, key=key)
    await record(
        connection,
        context.tenant_id,
        actor,
        "upload.requested",
        target=("upload", upload_id),
        details={"file_format": fmt.value, "size": size},
    )
    return UploadTicket(upload_id=upload_id, url=put.url, headers=put.headers, expires_at=put.expires_at)


async def complete_upload(
    unit_of_work: UnitOfWork, starter: WorkflowStarter, context: TenantContext, upload_id: UUID
) -> Upload:
    """The tenant says the file is sent: start inspecting it (size, type, checksum, header). Idempotent."""
    upload = await get_upload(unit_of_work, context, upload_id)
    if upload.status is UploadStatus.AWAITING_FILE:
        await starter.start_inspection(context, upload_id)
    return upload


async def get_upload(unit_of_work: UnitOfWork, context: TenantContext, upload_id: UUID) -> Upload:
    async with unit_of_work.transaction(context) as conn:
        upload = await tables.read_upload(conn, upload_id)
    if upload is None:
        raise UploadNotFound("no such upload")
    return upload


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
) -> Batch:
    """Stage the inspected upload as a batch of `dataset`, with the named mapping or, by default, the one saved
    for its columns. Idempotent per upload: asking again returns the upload's batch and nothing runs twice;
    asking for another dataset or mapping raises `AlreadyIngested`."""
    upload = await _inspected(unit_of_work, context, upload_id)
    assert upload.header is not None
    contract = CONTRACTS.get(dataset)
    if contract is None:
        raise InvalidMapping("unknown dataset")
    async with unit_of_work.transaction(context) as conn:
        if mapping_id is None:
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
                },
            )
    if (batch.dataset, batch.mapping_id) != (dataset, mapping_id):
        raise AlreadyIngested("the upload is already ingested as another dataset or with another mapping")
    if batch.status is BatchStatus.STAGING:  # also restarts a start that failed after the batch was recorded
        await starter.start_staging(context, upload_id, batch.id)
    return batch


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
