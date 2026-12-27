"""An agent's upload that arrives in parts, so that a broken link does not start a large file over (issue #328).

The upload is a row like any other. Its first part starts a multipart upload in the lake, and each part has its own
URL, for its exact size. The agent keeps the ETag the store answers for each part, and names them all at the end: the
gateway reads nothing from the lake, so only the agent knows which parts arrived. Joined, they are the one object that a
single PUT makes, written once, and inspected the same way.

Parts that are never joined are no object: nothing reads them. `abort_parts` deletes them, and the bucket's lifecycle
removes what an agent left behind (infra/lake/retention.json).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.ids import uuid7
from horizon.core.lake import TenantLake
from horizon.core.platform.object_storage import (
    MultipartNotFound,
    ObjectAlreadyExists,
    ObjectStorage,
    PartsRefused,
)
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor
from horizon.modules.ingestion.application.uploads import get_upload, record_request
from horizon.modules.ingestion.domain.agents import AgentQuotas, check_open_uploads
from horizon.modules.ingestion.domain.errors import InvalidParts, UploadExpired, UploadNotFound, UploadNotReady
from horizon.modules.ingestion.domain.uploads import (
    CONTENT_TYPE_OF,
    MAX_PARTS,
    PART_SIZE,
    RESUME_TTL,
    UPLOAD_URL_TTL,
    Upload,
    UploadStatus,
    check_upload,
    format_of,
    part_count,
    part_length,
    stored_name,
)
from horizon.modules.ingestion.infrastructure import agents_table, tables

logger = logging.getLogger("horizon.ingestion")


@dataclass(frozen=True, slots=True)
class PartsTicket:
    """An upload whose parts are asked for one by one, until `expires_at`."""

    upload_id: UUID
    part_size: int
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class PartTicket:
    """Where and how to send one part: a PUT to `url` with exactly `headers`, before `expires_at`."""

    url: str
    headers: Mapping[str, str]
    expires_at: datetime


async def request_parts_in(
    connection: AsyncConnection,
    storage: ObjectStorage,
    context: TenantContext,
    *,
    filename: str,
    content_type: str,
    size: int,
    max_bytes: int,
    actor: Actor,
) -> PartsTicket:
    """`request_upload_in` for a file in parts. It asks nothing of the store: the caller holds the tenant's lock."""
    fmt = format_of(content_type)
    check_upload(filename, size, max_bytes)
    if part_count(size, PART_SIZE) > MAX_PARTS:
        raise InvalidParts(f"a file has at most {MAX_PARTS} parts")
    upload_id = uuid7()
    await record_request(
        connection,
        context,
        upload_id,
        filename=filename,
        fmt=fmt,
        size=size,
        key=TenantLake(storage, context).upload_key(upload_id, stored_name(fmt)),
        actor=actor,
        part_size=PART_SIZE,
    )
    return PartsTicket(upload_id, PART_SIZE, datetime.now(UTC) + RESUME_TTL)


async def request_part(
    unit_of_work: UnitOfWork,
    storage: ObjectStorage,
    context: TenantContext,
    upload_id: UUID,
    number: int,
    *,
    quotas: AgentQuotas,
) -> PartTicket:
    """A URL for one part. An upload that is gone on with after its last URL ended is one more open upload of the
    tenant, within the same quota as a new one (`QuotaExceeded`); its bytes were counted when it was asked for.

    The first part starts the multipart upload; of two requests that do, one keeps its own and the other's is
    dropped."""
    upload = await _reserve(unit_of_work, context, upload_id, number, quotas)
    assert upload.part_size is not None
    size = part_length(upload.size, upload.part_size, number)
    lake, name = TenantLake(storage, context), stored_name(upload.file_format)
    multipart_id = upload.multipart_id
    if multipart_id is None:
        started = await lake.start_parts(upload.id, name, content_type=CONTENT_TYPE_OF[upload.file_format])
        async with unit_of_work.transaction(context) as conn:
            multipart_id = await tables.set_multipart(conn, upload_id, started)
        if started != multipart_id:
            await lake.drop_parts(upload.id, name, started)
    part = lake.presign_part(upload.id, name, multipart_id, number, size=size, expires=UPLOAD_URL_TTL)
    return PartTicket(part.url, part.headers, part.expires_at)


async def _reserve(
    unit_of_work: UnitOfWork, context: TenantContext, upload_id: UUID, number: int, quotas: AgentQuotas
) -> Upload:
    """The upload, checked to take part `number` now, and counted as open for as long as that part's URL works."""
    async with unit_of_work.transaction(context) as conn:
        upload = await tables.read_upload(conn, upload_id)
        if upload is not None and not upload.open(datetime.now(UTC)):
            await agents_table.lock_quotas(conn, context.tenant_id)
            upload = await tables.read_upload(conn, upload_id)  # another request may have opened it meanwhile
        if upload is None:
            raise UploadNotFound("no such upload")
        _check_part(upload, number)
        now = datetime.now(UTC)
        if not upload.open(now):
            used = await agents_table.usage(conn, upload_url_seconds=int(UPLOAD_URL_TTL.total_seconds()))
            check_open_uploads(quotas, used)
        await tables.set_url_expiry(conn, upload_id, now + UPLOAD_URL_TTL)
    return upload


def _check_part(upload: Upload, number: int) -> None:
    if upload.part_size is None:
        raise InvalidParts("the upload was not asked for in parts")
    part_length(upload.size, upload.part_size, number)  # it has such a part
    if upload.status is not UploadStatus.AWAITING_FILE:
        raise UploadNotReady(f"the upload is {upload.status.value}")
    if datetime.now(UTC) >= upload.created_at + RESUME_TTL:
        raise UploadExpired("the upload is too old to go on with: ask for a new one")


async def join_parts(
    unit_of_work: UnitOfWork,
    storage: ObjectStorage,
    context: TenantContext,
    upload_id: UUID,
    etags: Sequence[str] | None,
) -> None:
    """Make the file of an upload in parts, before its inspection. Does nothing for one that was asked for whole.

    Safe to repeat: when the store has no such unfinished upload any more, or has the file, an earlier call joined it.
    If it did not, inspection finds no file and says so (`not_received`)."""
    upload = await get_upload(unit_of_work, context, upload_id)
    if upload.part_size is None:
        if etags is not None:
            raise InvalidParts("the upload was not asked for in parts")
        return
    if upload.status is not UploadStatus.AWAITING_FILE:
        return
    count = part_count(upload.size, upload.part_size)
    if etags is None or len(etags) != count or upload.multipart_id is None:
        raise InvalidParts(f"the file has {count} parts, and all are sent and named before it is complete")
    try:
        await TenantLake(storage, context).join_parts(
            upload.id, stored_name(upload.file_format), upload.multipart_id, etags
        )
    except (MultipartNotFound, ObjectAlreadyExists):
        logger.info("the parts of an upload were joined before", extra={"upload_id": str(upload_id)})
    except PartsRefused:
        raise InvalidParts("these are not the parts that were sent") from None


async def abort_parts(
    unit_of_work: UnitOfWork, storage: ObjectStorage, context: TenantContext, upload_id: UUID
) -> None:
    """Delete the parts of an upload that its agent gave up. It stops counting as open. A file that was joined stays."""
    upload = await get_upload(unit_of_work, context, upload_id)
    if upload.part_size is None or upload.status is not UploadStatus.AWAITING_FILE:
        return
    if upload.multipart_id is not None:
        await TenantLake(storage, context).drop_parts(upload.id, stored_name(upload.file_format), upload.multipart_id)
    async with unit_of_work.transaction(context) as conn:
        await tables.set_url_expiry(conn, upload_id, datetime.now(UTC))
