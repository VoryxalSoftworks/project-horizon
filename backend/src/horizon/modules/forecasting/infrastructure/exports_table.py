"""`forecasting.exports`: one row per export, under the tenant's RLS."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Column,
    DateTime,
    Integer,
    MetaData,
    RowMapping,
    Table,
    Text,
    Uuid,
    func,
    null,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.data_scope import DataScope, limits_from_json, limits_to_json
from horizon.modules.forecasting.domain.exports import (
    ExportedPlan,
    ExportFormat,
    ExportKind,
    ExportRecord,
    ExportStatus,
)

metadata = MetaData(schema="forecasting")
exports = Table(
    "exports",
    metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("run_id", Uuid),
    Column("kind", Text, nullable=False),
    Column("format", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("rows", BigInteger),
    Column("bytes", BigInteger),
    Column("sha256", Text),
    Column("error_code", Text),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("finished_at", DateTime(timezone=True)),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    Column("plan_version_id", Uuid),
    Column("edits_seq", Integer),
    Column("release_id", Uuid),
    Column("data_scope_id", Uuid),
    Column("data_scope_limits", JSONB),
)


def _record(row: RowMapping) -> ExportRecord:
    return ExportRecord(
        id=row["id"],
        run_id=row["run_id"],
        kind=ExportKind(row["kind"]),
        format=ExportFormat(row["format"]),
        status=ExportStatus(row["status"]),
        rows=row["rows"],
        bytes=row["bytes"],
        sha256=row["sha256"],
        error_code=row["error_code"],
        created_at=row["created_at"],
        finished_at=row["finished_at"],
        expires_at=row["expires_at"],
        plan=None if row["plan_version_id"] is None else ExportedPlan(row["plan_version_id"], row["edits_seq"]),
        release_id=row["release_id"],
        data_scope=None
        if row["data_scope_id"] is None
        else DataScope(row["data_scope_id"], limits_from_json(row["data_scope_limits"])),
    )


async def insert_export(
    connection: AsyncConnection,
    tenant_id: UUID,
    export_id: UUID,
    run_id: UUID | None,
    kind: ExportKind,
    fmt: ExportFormat,
    *,
    now: datetime,
    expires_at: datetime,
    plan: ExportedPlan | None = None,
    release_id: UUID | None = None,
    data_scope: DataScope | None = None,
) -> ExportRecord:
    statement = (
        exports.insert()
        .values(
            tenant_id=tenant_id,
            id=export_id,
            run_id=run_id,
            kind=kind.value,
            format=fmt.value,
            created_at=now,
            expires_at=expires_at,
            plan_version_id=None if plan is None else plan.version_id,
            edits_seq=None if plan is None else plan.edits_seq,
            release_id=release_id,
            data_scope_id=None if data_scope is None else data_scope.id,
            data_scope_limits=null() if data_scope is None else limits_to_json(data_scope.limits),
        )
        .returning(*exports.c)
    )
    return _record((await connection.execute(statement)).mappings().one())


async def lock_requests(
    connection: AsyncConnection,
    tenant_id: UUID,
    of: UUID,
    kind: ExportKind,
    fmt: ExportFormat,
    plan: ExportedPlan | None = None,
    data_scope: DataScope | None = None,
) -> None:
    """Let one request for the export of this kind and format of a run, a release or a plan decide at a time, until this
    transaction ends: two at once make one export. An advisory lock, since the API may not lock the run's row."""
    key = f"forecasting.export:{tenant_id}:{of}:{kind.value}:{fmt.value}"
    if plan is not None:
        key += f":{plan.version_id}:{plan.edits_seq}"
    if data_scope is not None:
        key += f":{data_scope.id}"
    await connection.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})


async def get_export(connection: AsyncConnection, export_id: UUID) -> ExportRecord | None:
    row = (await connection.execute(select(exports).where(exports.c.id == export_id))).mappings().one_or_none()
    return None if row is None else _record(row)


async def latest_export(
    connection: AsyncConnection,
    of: UUID,
    kind: ExportKind,
    fmt: ExportFormat,
    plan: ExportedPlan | None = None,
    data_scope: DataScope | None = None,
) -> ExportRecord | None:
    """The newest export of this kind and format of a run or a release or, with `plan`, that of the plan version
    with those edits: made under this data scope, or of the whole."""
    source = exports.c.release_id if kind is ExportKind.RELEASE else exports.c.run_id
    query = (
        select(exports)
        .where(source == of, exports.c.kind == kind.value, exports.c.format == fmt.value)
        .where(exports.c.data_scope_id.is_not_distinct_from(None if data_scope is None else data_scope.id))
        .order_by(exports.c.created_at.desc())
        .limit(1)
    )
    if plan is not None:
        query = query.where(exports.c.plan_version_id == plan.version_id, exports.c.edits_seq == plan.edits_seq)
    row = (await connection.execute(query)).mappings().one_or_none()
    return None if row is None else _record(row)


async def finish_export(
    connection: AsyncConnection,
    export_id: UUID,
    *,
    rows: int | None = None,
    size: int | None = None,
    sha256: str | None = None,
    error_code: str | None = None,
) -> ExportRecord | None:
    """Mark a queued export ready (with its file's facts) or failed (with a code). An export that is no longer
    queued is left as it is and returned as None: a repeated activity changes nothing."""
    status = ExportStatus.FAILED if error_code is not None else ExportStatus.READY
    statement = (
        update(exports)
        .where(exports.c.id == export_id, exports.c.status == ExportStatus.QUEUED.value)
        .values(
            status=status.value,
            rows=rows,
            bytes=size,
            sha256=sha256,
            error_code=error_code,
            finished_at=func.greatest(func.now(), exports.c.created_at),
        )
        .returning(*exports.c)
    )
    row = (await connection.execute(statement)).mappings().one_or_none()
    return None if row is None else _record(row)
