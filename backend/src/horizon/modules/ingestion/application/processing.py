"""Use cases on the worker side: inspect an uploaded file, and stage it as a canonical batch in `raw/`.

Both run as Temporal activities for the tenant of a verified grant, and both are idempotent: a step that
already finished returns its result, and a retried stage never rewrites a finished table. A problem with
the file is recorded on the upload or the batch for the tenant to see, not raised: retrying cannot fix it.
Errors from the database or the store are raised, so Temporal retries them.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from horizon.core.canonical.contracts import CONTRACTS
from horizon.core.lake import LakePrefix, TenantLake
from horizon.core.platform.object_storage import ObjectNotFound, ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.ingestion.domain.conform import conform
from horizon.modules.ingestion.domain.errors import (
    BatchNotFound,
    ConformFailed,
    FileNotYetReceived,
    InvalidHeader,
    UploadNotFound,
)
from horizon.modules.ingestion.domain.mapping import ColumnMapping, header_signature, normalise_header
from horizon.modules.ingestion.domain.uploads import (
    SNIFF_BYTES,
    UPLOAD_URL_TTL,
    Batch,
    BatchStatus,
    FileFormat,
    Rejection,
    Upload,
    UploadStatus,
    sniff,
    stored_name,
)
from horizon.modules.ingestion.infrastructure import tables
from horizon.modules.ingestion.infrastructure.parquet_reader import ParquetRefused, inspect_parquet, stage_parquet
from horizon.modules.ingestion.infrastructure.parsing import TooManyRows, UnreadableFile, read_header, read_rows

logger = logging.getLogger("horizon.ingestion")


async def inspect_upload(
    unit_of_work: UnitOfWork, storage: ObjectStorage, context: TenantContext, upload_id: UUID, *, actor: Actor
) -> Upload:
    """Check the received file against what was declared, record its checksum and header, or reject it.

    Raises `FileNotYetReceived` while the file is missing and its URL still works: the tenant may still be
    sending it. Once the URL has expired a missing file is rejected, so nothing can arrive after the verdict.
    """
    async with unit_of_work.transaction(context) as conn:
        upload = await tables.read_upload(conn, upload_id)
    if upload is None:
        raise UploadNotFound("no such upload")
    if upload.status is not UploadStatus.AWAITING_FILE:
        return upload
    received = await _receive(storage, context, upload)
    if received is None and datetime.now(UTC) < upload.created_at + UPLOAD_URL_TTL:
        raise FileNotYetReceived("the upload's file has not arrived yet")
    if received is None:
        received = Rejection.NOT_RECEIVED
    target = ("upload", upload_id)
    async with unit_of_work.transaction(context) as conn:
        if isinstance(received, Rejection):
            if await tables.mark_rejected(conn, upload_id, received):
                reason = {"rejection": received.value}
                await record(conn, context.tenant_id, actor, "upload.rejected", target=target, details=reason)
        else:
            sha256, header = received
            signature = header_signature(header)
            if await tables.mark_inspected(conn, upload_id, sha256=sha256, header=header, header_signature=signature):
                await record(
                    conn, context.tenant_id, actor, "upload.inspected", target=target, details={"sha256": sha256}
                )
        inspected = await tables.read_upload(conn, upload_id)
    assert inspected is not None
    logger.info(
        "upload inspected",
        extra={"upload_id": str(upload_id), "status": inspected.status.value, "rejection": inspected.rejection},
    )
    return inspected


async def stage_batch(
    unit_of_work: UnitOfWork, storage: ObjectStorage, context: TenantContext, batch_id: UUID, *, actor: Actor
) -> Batch:
    """Parse the batch's file with the mapping recorded on the batch, conform it to the dataset's contract,
    and write it to `raw/{dataset}/ingest_date=…/batch={batch_id}/`. The file itself is only read."""
    async with unit_of_work.transaction(context) as conn:
        batch = await tables.read_batch(conn, batch_id)
        if batch is None:
            raise BatchNotFound("no such batch")
        upload = await tables.read_upload(conn, batch.upload_id)
        content = await tables.read_batch_mapping(conn, batch_id)
    assert upload is not None
    if batch.status is not BatchStatus.STAGING:
        return batch
    lake = TenantLake(storage, context)
    prefix = lake.layout.raw(batch.dataset, batch.ingest_date, batch.id)
    rows: int | None = None
    problems: list[dict[str, object]] = []
    if await lake.has_table(prefix):  # written by an attempt that failed before recording it
        rows = (await lake.table_manifest(prefix)).rows
    elif upload.file_format is FileFormat.PARQUET:
        rows, problems = await _stage_parquet(lake, prefix, upload, ColumnMapping.from_dict(content))
    else:
        data = await _file(storage, context, upload)
        if data is None or hashlib.sha256(data).hexdigest() != upload.sha256:
            problems = [{"rule": "file", "reason": Rejection.CHANGED.value}]
        else:
            mapping = ColumnMapping.from_dict(content)
            try:
                text = await asyncio.to_thread(read_rows, data, upload.file_format, mapping.options)
                text = text.rename_columns(list(normalise_header(text.column_names)))
                table = await asyncio.to_thread(conform, text, mapping, CONTRACTS[batch.dataset])
            except ConformFailed as failed:
                problems = [problem.as_dict() for problem in failed.problems]
            except TooManyRows:
                problems = [{"rule": "file", "reason": Rejection.TOO_MANY_ROWS.value}]
            except (UnreadableFile, InvalidHeader):
                problems = [{"rule": "file", "reason": Rejection.UNREADABLE.value}]
            else:
                if table.num_rows == 0:
                    problems = [{"rule": "file", "reason": Rejection.EMPTY.value}]
                else:
                    await lake.write_table(prefix, table)
                    rows = table.num_rows
    target = ("batch", batch_id)
    async with unit_of_work.transaction(context) as conn:
        if rows is not None:
            if await tables.mark_staged(conn, batch_id, raw_prefix=prefix.key, rows=rows):
                await record(conn, context.tenant_id, actor, "batch.staged", target=target, details={"rows": rows})
        elif await tables.mark_failed(conn, batch_id, problems):
            count = {"problems": len(problems)}
            await record(conn, context.tenant_id, actor, "batch.failed", target=target, details=count)
        staged = await tables.read_batch(conn, batch_id)
    assert staged is not None
    logger.info(
        "batch staged",
        extra={
            "batch_id": str(batch_id),
            "status": staged.status.value,
            "rows": staged.rows,
            "problems": len(problems),
        },
    )
    return staged


async def _receive(
    storage: ObjectStorage, context: TenantContext, upload: Upload
) -> tuple[str, tuple[str, ...]] | Rejection | None:
    """The received file's SHA-256 and header, why it is refused, or None when it is not there."""
    if upload.file_format is FileFormat.PARQUET:
        return await _receive_parquet(TenantLake(storage, context), upload)
    data = await _file(storage, context, upload)
    if data is None:
        return None
    if len(data) != upload.size:
        return Rejection.SIZE_MISMATCH
    if sniff(data[:SNIFF_BYTES]) is not upload.file_format:
        return Rejection.TYPE_MISMATCH
    try:
        header = normalise_header(await asyncio.to_thread(read_header, data, upload.file_format))
    except UnreadableFile:
        return Rejection.UNREADABLE
    except InvalidHeader:
        return Rejection.INVALID_HEADER
    except TooManyRows:
        return Rejection.TOO_MANY_ROWS
    return hashlib.sha256(data).hexdigest(), header


async def _receive_parquet(lake: TenantLake, upload: Upload) -> tuple[str, tuple[str, ...]] | Rejection | None:
    """As `_receive`. The file goes to disk, and a process of its own reads it (`parquet_reader`)."""
    with tempfile.TemporaryDirectory(prefix="horizon-upload-", ignore_cleanup_errors=True) as directory:
        path = Path(directory) / stored_name(upload.file_format)
        try:
            sha256 = await lake.download_file(lake.layout.uploads(upload.id), path.name, path)
        except ObjectNotFound:
            return None
        if path.stat().st_size != upload.size:
            return Rejection.SIZE_MISMATCH
        if sniff(await asyncio.to_thread(_head, path)) is not upload.file_format:
            return Rejection.TYPE_MISMATCH
        try:
            return sha256, await inspect_parquet(path)
        except ParquetRefused as refused:
            return refused.rejection


async def _stage_parquet(
    lake: TenantLake, prefix: LakePrefix, upload: Upload, mapping: ColumnMapping
) -> tuple[int | None, list[dict[str, object]]]:
    """Stage a Parquet file under `prefix`: its rows, or None and the problems. Neither the file nor its rows are
    ever whole in memory."""
    with tempfile.TemporaryDirectory(prefix="horizon-stage-", ignore_cleanup_errors=True) as directory:
        path = Path(directory) / stored_name(upload.file_format)
        try:
            if await lake.download_file(lake.layout.uploads(upload.id), path.name, path) != upload.sha256:
                raise ParquetRefused(Rejection.CHANGED)
            staged = await stage_parquet(path, mapping, Path(directory))
        except ObjectNotFound:
            return None, [{"rule": "file", "reason": Rejection.CHANGED.value}]
        except ParquetRefused as refused:
            return None, [{"rule": "file", "reason": refused.rejection.value}]
        if staged.problems:
            return None, list(staged.problems)
        if not staged.parts:
            return None, [{"rule": "file", "reason": Rejection.EMPTY.value}]
        await lake.write_table_files(prefix, staged.parts)
        return sum(rows for _, rows in staged.parts), []


def _head(path: Path) -> bytes:
    with path.open("rb") as file:
        return file.read(SNIFF_BYTES)


async def _file(storage: ObjectStorage, context: TenantContext, upload: Upload) -> bytes | None:
    lake = TenantLake(storage, context)
    try:
        return await lake.read_file(lake.layout.uploads(upload.id), stored_name(upload.file_format))
    except ObjectNotFound:
        return None
