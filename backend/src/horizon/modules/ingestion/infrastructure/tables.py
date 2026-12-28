"""The ingestion tables (migration 20261211_1900_ingestion) and their reads and writes. Every function runs
inside a tenant transaction (horizon.core.unit_of_work): RLS keeps each call to the bound tenant's rows."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Column,
    ColumnElement,
    Date,
    DateTime,
    Integer,
    MetaData,
    RowMapping,
    SmallInteger,
    Table,
    Text,
    Uuid,
    column,
    func,
    select,
    table,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.pagination import PageParams, paginate, query_digest
from horizon.core.ids import uuid7
from horizon.modules.ingestion.domain.uploads import (
    Batch,
    BatchSource,
    BatchStatus,
    FileFormat,
    Rejection,
    Upload,
    UploadBatch,
    UploadStatus,
)
from horizon.modules.ingestion.domain.window import Window

metadata = MetaData(schema="ingestion")

uploads = Table(
    "uploads",
    metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("filename", Text, nullable=False),
    Column("file_format", Text, nullable=False),
    Column("size", BigInteger, nullable=False),
    Column("object_key", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("sha256", Text),
    Column("header", JSONB),
    Column("header_signature", Text),
    Column("rejection", Text),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("run_attempt", SmallInteger, nullable=False),
    Column("part_size", Integer),
    Column("multipart_id", Text),
    Column("url_expires_at", DateTime(timezone=True)),  # of the last part's URL
)

column_mappings = Table(
    "column_mappings",
    metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("dataset", Text, nullable=False),
    Column("header_signature", Text, nullable=False),
    Column("mapping", JSONB, nullable=False),
    Column("version", Integer, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

batches = Table(
    "batches",
    metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("upload_id", Uuid, nullable=False),
    Column("dataset", Text, nullable=False),
    Column("contract_version", Integer, nullable=False),
    Column("mapping_id", Uuid, nullable=False),
    Column("mapping_version", Integer, nullable=False),
    Column("mapping", JSONB, nullable=False),
    Column("status", Text, nullable=False),
    Column("ingest_date", Date, nullable=False),
    Column("raw_prefix", Text),
    Column("rows", BigInteger),
    Column("problems", JSONB, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("finished_at", DateTime(timezone=True)),
    Column("run_attempt", SmallInteger, nullable=False),
    Column("source_mapping_id", Uuid),
    Column("source_version", Integer),
    Column("window_first", Date),
    Column("window_last", Date),
)

# The tables that refer to batches are in their own modules; this one is only what a batch says about itself.
_SNAPSHOTS = tuple(
    table(name, column("batch_id", Uuid), column("id", Uuid), schema="ingestion")
    for name in ("demand_snapshots", "inventory_snapshots")
)
_SELECT_BATCH = select(
    batches,
    func.coalesce(*(select(t.c.id).where(t.c.batch_id == batches.c.id).scalar_subquery() for t in _SNAPSHOTS)).label(
        "snapshot_id"
    ),
)

_SELECT_UPLOAD = select(
    uploads,
    batches.c.id.label("batch_id"),
    batches.c.dataset.label("batch_dataset"),
    batches.c.status.label("batch_status"),
).outerjoin(batches, (batches.c.tenant_id == uploads.c.tenant_id) & (batches.c.upload_id == uploads.c.id))


# ---- uploads ---------------------------------------------------------------------------------------------- #


async def insert_upload(
    conn: AsyncConnection,
    tenant_id: UUID,
    upload_id: UUID,
    *,
    filename: str,
    fmt: FileFormat,
    size: int,
    key: str,
    part_size: int | None = None,
) -> None:
    values = {"filename": filename, "file_format": fmt.value, "size": size, "object_key": key}
    if part_size is not None:
        values["part_size"] = part_size
    await conn.execute(insert(uploads).values(tenant_id=tenant_id, id=upload_id, **values))


async def set_multipart(conn: AsyncConnection, upload_id: UUID, multipart_id: str) -> str:
    """Record the store's id of an upload in parts, unless another request did. Returns the one recorded."""
    await conn.execute(
        update(uploads)
        .where(uploads.c.id == upload_id, uploads.c.multipart_id.is_(None))
        .values(multipart_id=multipart_id)
    )
    return str((await conn.execute(select(uploads.c.multipart_id).where(uploads.c.id == upload_id))).scalar_one())


async def set_url_expiry(conn: AsyncConnection, upload_id: UUID, expires_at: datetime) -> None:
    """Until when the upload counts as open (`agents_table.usage`)."""
    await conn.execute(update(uploads).where(uploads.c.id == upload_id).values(url_expires_at=expires_at))


async def read_upload(conn: AsyncConnection, upload_id: UUID) -> Upload | None:
    row = (await conn.execute(_SELECT_UPLOAD.where(uploads.c.id == upload_id))).mappings().first()
    return None if row is None else _upload(row)


async def list_uploads(conn: AsyncConnection, page: PageParams) -> tuple[list[Upload], str | None]:
    """One page of the tenant's uploads, newest first: their ids are ordered by time."""
    rows, cursor = await paginate(
        conn, _SELECT_UPLOAD, [uploads.c.id], page, query_id=query_digest("uploads"), descending=True
    )
    return [_upload(row._mapping) for row in rows], cursor


async def mark_inspected(
    conn: AsyncConnection, upload_id: UUID, *, sha256: str, header: Sequence[str], header_signature: str
) -> bool:
    """Record what inspection found. False when another attempt already decided."""
    result = await conn.execute(
        update(uploads)
        .where(uploads.c.id == upload_id, uploads.c.status == UploadStatus.AWAITING_FILE.value)
        .values(
            status=UploadStatus.INSPECTED.value,
            sha256=sha256,
            header=list(header),
            header_signature=header_signature,
            updated_at=func.now(),
        )
    )
    return result.rowcount == 1


async def mark_rejected(conn: AsyncConnection, upload_id: UUID, rejection: Rejection) -> bool:
    """Record why the file is refused. False when another attempt already decided."""
    result = await conn.execute(
        update(uploads)
        .where(uploads.c.id == upload_id, uploads.c.status == UploadStatus.AWAITING_FILE.value)
        .values(status=UploadStatus.REJECTED.value, rejection=rejection.value, updated_at=func.now())
    )
    return result.rowcount == 1


def _upload(row: RowMapping) -> Upload:
    return Upload(
        id=row["id"],
        filename=row["filename"],
        file_format=FileFormat(row["file_format"]),
        size=row["size"],
        key=row["object_key"],
        status=UploadStatus(row["status"]),
        sha256=row["sha256"],
        header=None if row["header"] is None else tuple(row["header"]),
        header_signature=row["header_signature"],
        rejection=None if row["rejection"] is None else Rejection(row["rejection"]),
        batch=None
        if row["batch_id"] is None
        else UploadBatch(row["batch_id"], row["batch_dataset"], BatchStatus(row["batch_status"])),
        created_at=row["created_at"],
        run_attempt=row["run_attempt"],
        part_size=row["part_size"],
        multipart_id=row["multipart_id"],
        url_expires_at=row["url_expires_at"],
    )


# An upload waits for its inspection while `awaiting_file`; a batch for its stage workflow while one of these.
# The last attempt (the column's CHECK): an attempt that keeps failing is not started again past it.
MAX_ATTEMPTS = 100
_BATCH_WAITING = (BatchStatus.STAGING.value, BatchStatus.STAGED.value, BatchStatus.VALIDATED.value)


async def next_upload_attempt(conn: AsyncConnection, upload_id: UUID, seen: int) -> int | None:
    """Take the attempt after `seen` for the upload's inspection, if no other request took it: the upload's
    current attempt while it still waits for its inspection, None once it has a result."""
    waiting = (uploads.c.id == upload_id) & (uploads.c.status == UploadStatus.AWAITING_FILE.value)
    return await _next_attempt(conn, uploads, waiting, seen)


async def next_batch_attempt(conn: AsyncConnection, batch_id: UUID, seen: int) -> int | None:
    """As `next_upload_attempt`, for a batch's stage workflow."""
    waiting = (batches.c.id == batch_id) & batches.c.status.in_(_BATCH_WAITING)
    return await _next_attempt(conn, batches, waiting, seen)


async def _next_attempt(conn: AsyncConnection, of: Table, waiting: ColumnElement[bool], seen: int) -> int | None:
    taken = await conn.execute(
        update(of)
        .where(waiting, of.c.run_attempt == seen, of.c.run_attempt < MAX_ATTEMPTS)
        .values(run_attempt=of.c.run_attempt + 1)
        .returning(of.c.run_attempt)
    )
    attempt = taken.scalar_one_or_none()
    if attempt is None:  # another request took it, or the row has its result: read which
        attempt = (await conn.execute(select(of.c.run_attempt).where(waiting))).scalar_one_or_none()
    return None if attempt is None else int(attempt)


# ---- column mappings -------------------------------------------------------------------------------------- #


async def upsert_mapping(
    conn: AsyncConnection, tenant_id: UUID, *, dataset: str, header_signature: str, mapping: Mapping[str, object]
) -> tuple[UUID, int, bool]:
    """Save the tenant's mapping for this dataset and header: a new one at version 1, or the existing one
    replaced at its next version. Saving the same mapping again changes nothing (a retried PUT must not make a
    version). Returns its id and version, and whether this call changed anything."""
    values = insert(column_mappings).values(
        tenant_id=tenant_id, id=uuid7(), dataset=dataset, header_signature=header_signature, mapping=dict(mapping)
    )
    statement = values.on_conflict_do_update(
        index_elements=["tenant_id", "dataset", "header_signature"],
        set_={
            "mapping": values.excluded.mapping,
            "version": column_mappings.c.version + 1,
            "updated_at": func.now(),
        },
        where=column_mappings.c.mapping.is_distinct_from(values.excluded.mapping),
    ).returning(column_mappings.c.id, column_mappings.c.version)
    row = (await conn.execute(statement)).first()
    changed = row is not None
    if row is None:  # the same mapping was already saved
        row = (
            await conn.execute(
                select(column_mappings.c.id, column_mappings.c.version).where(
                    column_mappings.c.tenant_id == tenant_id,
                    column_mappings.c.dataset == dataset,
                    column_mappings.c.header_signature == header_signature,
                )
            )
        ).one()
    return row.id, row.version, changed


def source_signature(mapping_id: UUID, version: int) -> str:
    """The `header_signature` of the column mapping that belongs to a version of a source mapping. No header has it: a
    header's signature is a digest of column names, which hold no NUL."""
    return hashlib.sha256(f"\x00source-mapping:{mapping_id}:{version}".encode()).hexdigest()


async def read_mapping(conn: AsyncConnection, mapping_id: UUID) -> tuple[str, Mapping[str, object], int] | None:
    """The mapping's dataset, content and version."""
    row = (
        await conn.execute(
            select(column_mappings.c.dataset, column_mappings.c.mapping, column_mappings.c.version).where(
                column_mappings.c.id == mapping_id
            )
        )
    ).first()
    return None if row is None else (row.dataset, row.mapping, row.version)


async def find_mapping(
    conn: AsyncConnection, *, dataset: str, header_signature: str
) -> tuple[UUID, Mapping[str, object], int] | None:
    """The tenant's saved mapping for this dataset and header: its id, content and version."""
    row = (
        await conn.execute(
            select(column_mappings.c.id, column_mappings.c.mapping, column_mappings.c.version).where(
                column_mappings.c.dataset == dataset, column_mappings.c.header_signature == header_signature
            )
        )
    ).first()
    return None if row is None else (row.id, row.mapping, row.version)


# ---- batches ---------------------------------------------------------------------------------------------- #


async def insert_batch(
    conn: AsyncConnection,
    tenant_id: UUID,
    *,
    upload_id: UUID,
    dataset: str,
    contract_version: int,
    mapping_id: UUID,
    mapping_version: int,
    mapping: Mapping[str, object],
    ingest_date: date,
    source: BatchSource | None = None,
) -> tuple[Batch, bool]:
    """The upload's batch: a new one (True), or the one it already has. One upload, one batch."""
    result = await conn.execute(
        insert(batches)
        .values(
            tenant_id=tenant_id,
            id=uuid7(),
            upload_id=upload_id,
            dataset=dataset,
            contract_version=contract_version,
            mapping_id=mapping_id,
            mapping_version=mapping_version,
            mapping=dict(mapping),
            ingest_date=ingest_date,
            source_mapping_id=None if source is None else source.mapping_id,
            source_version=None if source is None else source.version,
            window_first=None if source is None or source.window is None else source.window.first,
            window_last=None if source is None or source.window is None else source.window.last,
        )
        .on_conflict_do_nothing(index_elements=["tenant_id", "upload_id"])
    )
    row = (await conn.execute(_SELECT_BATCH.where(batches.c.upload_id == upload_id))).mappings().one()
    return _batch(row), result.rowcount == 1


async def read_batch(conn: AsyncConnection, batch_id: UUID) -> Batch | None:
    row = (await conn.execute(_SELECT_BATCH.where(batches.c.id == batch_id))).mappings().first()
    return None if row is None else _batch(row)


async def latest_validated(conn: AsyncConnection, datasets: Sequence[str]) -> dict[str, Batch]:
    """The tenant's newest `validated` batch of each of `datasets` that has one."""
    rows = (
        await conn.execute(
            _SELECT_BATCH.where(batches.c.dataset.in_(datasets), batches.c.status == BatchStatus.VALIDATED.value)
            .order_by(batches.c.dataset, batches.c.created_at.desc(), batches.c.id.desc())
            .distinct(batches.c.dataset)
        )
    ).mappings()
    return {row["dataset"]: _batch(row) for row in rows}


async def read_batch_mapping(conn: AsyncConnection, batch_id: UUID) -> Mapping[str, object]:
    return (await conn.execute(select(batches.c.mapping).where(batches.c.id == batch_id))).scalar_one()  # type: ignore[no-any-return]


async def mark_staged(conn: AsyncConnection, batch_id: UUID, *, raw_prefix: str, rows: int) -> bool:
    """False when another attempt already decided."""
    result = await conn.execute(
        update(batches)
        .where(batches.c.id == batch_id, batches.c.status == BatchStatus.STAGING.value)
        .values(status=BatchStatus.STAGED.value, raw_prefix=raw_prefix, rows=rows)
    )
    return result.rowcount == 1


async def mark_checked(conn: AsyncConnection, batch_id: UUID, status: BatchStatus) -> bool:
    """Record the data quality verdict on a staged batch. False when it is no longer staged."""
    result = await conn.execute(
        update(batches)
        .where(batches.c.id == batch_id, batches.c.status == BatchStatus.STAGED.value)
        .values(status=status.value, finished_at=func.now())
    )
    return result.rowcount == 1


async def mark_committed(conn: AsyncConnection, batch_id: UUID) -> None:
    """Call it in the transaction that commits the batch, which holds the lock of what it commits into and has
    seen it `validated`. `finished_at` is the time of this call, not of the transaction's start."""
    result = await conn.execute(
        update(batches)
        .where(batches.c.id == batch_id, batches.c.status == BatchStatus.VALIDATED.value)
        .values(status=BatchStatus.COMMITTED.value, finished_at=func.clock_timestamp())
    )
    if result.rowcount != 1:
        raise RuntimeError("a batch being committed was not validated")


async def mark_failed(
    conn: AsyncConnection,
    batch_id: UUID,
    problems: Sequence[Mapping[str, object]],
    *,
    from_status: BatchStatus = BatchStatus.STAGING,
) -> bool:
    """Mark a batch in `from_status` failed. False when another attempt already decided."""
    result = await conn.execute(
        update(batches)
        .where(batches.c.id == batch_id, batches.c.status == from_status.value)
        .values(status=BatchStatus.FAILED.value, problems=[dict(p) for p in problems], finished_at=func.now())
    )
    return result.rowcount == 1


def _batch(row: RowMapping) -> Batch:
    return Batch(
        id=row["id"],
        upload_id=row["upload_id"],
        dataset=row["dataset"],
        contract_version=row["contract_version"],
        mapping_id=row["mapping_id"],
        mapping_version=row["mapping_version"],
        status=BatchStatus(row["status"]),
        ingest_date=row["ingest_date"],
        raw_prefix=row["raw_prefix"],
        rows=row["rows"],
        problems=tuple(row["problems"]),
        created_at=row["created_at"],
        finished_at=row["finished_at"],
        snapshot_id=row["snapshot_id"],
        run_attempt=row["run_attempt"],
        source=_source(row),
    )


def _source(row: RowMapping) -> BatchSource | None:
    if row["source_mapping_id"] is None:
        return None
    window = None if row["window_first"] is None else Window(row["window_first"], row["window_last"])
    return BatchSource(row["source_mapping_id"], row["source_version"], window)
