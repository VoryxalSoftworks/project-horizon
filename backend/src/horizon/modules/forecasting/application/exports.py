"""Exports of a completed forecast run (issue #151) and of a plan version (issue #314): request, read,
download, and the worker's end of each.

The API's side imports nothing heavy (no polars, no models): the file is made by the worker
(`export_files.make_export`). Requests and downloads are audited in the transaction that records them.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.ids import uuid7
from horizon.core.lake import TenantLake
from horizon.core.platform.object_storage import ObjectStorage, PresignedGet
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit import api as audit
from horizon.modules.forecasting.domain.exports import (
    EXPORT_TTL,
    LINK_TTL,
    ExportedPlan,
    ExportExpired,
    ExportFormat,
    ExportKind,
    ExportNotFound,
    ExportNotReady,
    ExportRecord,
    ExportStatus,
    ExportTooLarge,
)
from horizon.modules.forecasting.domain.runs import RunNotCompleted, RunNotFound, RunStatus
from horizon.modules.forecasting.infrastructure import exports_table, runs_table

EXPORT = "export"  # the audit target's type
# Starts the export's workflow for the tenant; starting it again for the same export starts nothing.
StartExport = Callable[[TenantContext, UUID], Awaitable[None]]


def _now() -> datetime:
    return datetime.now(UTC)


async def request_export(
    unit_of_work: UnitOfWork,
    start: StartExport,
    context: TenantContext,
    run_id: UUID,
    kind: ExportKind,
    fmt: ExportFormat,
    *,
    actor: audit.Actor,
) -> ExportRecord:
    """An export of a completed run, made in the background. The run's export of the same kind and format is
    returned instead while it is made, or being made, and not about to expire: asking twice makes one file.
    Raises `RunNotFound` (another tenant's run too), `RunNotCompleted`, or `ExportTooLarge` once an XLSX of the run
    has failed for its size (the first request learns it from the export's status)."""
    async with unit_of_work.transaction(context) as connection:
        run = await runs_table.get_run(connection, run_id)
        if run is None:
            raise RunNotFound("no such forecast run")
        if run.status is not RunStatus.COMPLETED:
            raise RunNotCompleted("only a completed run is exported")
        export = await _find_or_add(connection, context, run_id, kind, fmt, actor=actor)
    return await _started(start, context, export)


async def request_plan_export(
    unit_of_work: UnitOfWork,
    start: StartExport,
    context: TenantContext,
    run_id: UUID,
    plan: ExportedPlan,
    fmt: ExportFormat,
    *,
    actor: audit.Actor,
) -> ExportRecord:
    """The same for a plan version of the tenant, built on `run_id`, with its edits up to `plan.edits_seq`: the caller
    found all three. An export with other edits is another export. Raises `ExportTooLarge`."""
    async with unit_of_work.transaction(context) as connection:
        export = await _find_or_add(connection, context, run_id, ExportKind.PLAN, fmt, plan, actor=actor)
    return await _started(start, context, export)


async def request_release_export(
    unit_of_work: UnitOfWork,
    start: StartExport,
    context: TenantContext,
    release_id: UUID,
    fmt: ExportFormat,
    *,
    actor: audit.Actor,
) -> ExportRecord:
    """The same for a purchase release of the tenant, which the caller found. Its lines never change."""
    async with unit_of_work.transaction(context) as connection:
        export = await _find_or_add(connection, context, release_id, ExportKind.RELEASE, fmt, actor=actor)
    return await _started(start, context, export)


async def _find_or_add(
    connection: AsyncConnection,
    context: TenantContext,
    of: UUID,
    kind: ExportKind,
    fmt: ExportFormat,
    plan: ExportedPlan | None = None,
    *,
    actor: audit.Actor,
) -> ExportRecord:
    """The export to reuse, or a new one, audited. `of` is the run, or the release."""
    now = _now()
    await exports_table.lock_requests(connection, context.tenant_id, of, kind, fmt, plan)
    found = await exports_table.latest_export(connection, of, kind, fmt, plan)
    if found is not None and found.reusable(now):
        return found
    export = await exports_table.insert_export(
        connection,
        context.tenant_id,
        uuid7(),
        None if kind is ExportKind.RELEASE else of,
        kind,
        fmt,
        now=now,
        expires_at=now + EXPORT_TTL,
        plan=plan,
        release_id=of if kind is ExportKind.RELEASE else None,
    )
    details = {**_source(export), "format": fmt.value}
    await audit.record(
        connection, context.tenant_id, actor, "export.requested", target=(EXPORT, export.id), details=details
    )
    return export


def _source(export: ExportRecord) -> dict[str, str | int | None]:
    """What the export is of, for the audit log."""
    of = {"run_id": str(export.run_id)} if export.release_id is None else {"release_id": str(export.release_id)}
    source: dict[str, str | int | None] = {**of, "kind": export.kind.value}
    if export.plan is not None:
        source |= {"plan_version_id": str(export.plan.version_id), "edits_seq": export.plan.edits_seq}
    return source


async def _started(start: StartExport, context: TenantContext, export: ExportRecord) -> ExportRecord:
    if export.status is ExportStatus.FAILED:  # it failed in a way asking again repeats
        raise ExportTooLarge("this export does not fit in one worksheet; export it as CSV or Parquet")
    if export.status is ExportStatus.QUEUED:
        await start(context, export.id)  # after the commit: the workflow finds the row. Again if a start was lost.
    return export


async def get_export(unit_of_work: UnitOfWork, context: TenantContext, export_id: UUID) -> ExportRecord:
    async with unit_of_work.transaction(context) as connection:
        export = await exports_table.get_export(connection, export_id)
    if export is None:
        raise ExportNotFound("no such export")
    return export


async def download_export(
    unit_of_work: UnitOfWork, storage: ObjectStorage, context: TenantContext, export_id: UUID, *, actor: audit.Actor
) -> PresignedGet:
    """A link to the export's file for `LINK_TTL`, audited. Raises `ExportNotFound`, `ExportNotReady` (queued or
    failed: its status says which) or `ExportExpired`."""
    async with unit_of_work.transaction(context) as connection:
        export = await exports_table.get_export(connection, export_id)
        if export is None:
            raise ExportNotFound("no such export")
        if export.expired(_now()):
            raise ExportExpired("this export has expired; request it again")
        if export.status is not ExportStatus.READY:
            raise ExportNotReady(f"this export is {export.status.value}")
        await audit.record(
            connection,
            context.tenant_id,
            actor,
            "export.downloaded",
            target=(EXPORT, export.id),
            details=_source(export),
        )
    return TenantLake(storage, context).presign_download(export.id, export.filename, expires=LINK_TTL)


async def finish_export(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    export_id: UUID,
    *,
    rows: int | None = None,
    size: int | None = None,
    sha256: str | None = None,
    error_code: str | None = None,
    actor: audit.Actor,
) -> ExportStatus:
    """The worker's end: the export is ready with its file's facts, or failed with a code. Done once; a repeated
    call returns the status it has."""
    async with unit_of_work.transaction(context) as connection:
        done = await exports_table.finish_export(
            connection, export_id, rows=rows, size=size, sha256=sha256, error_code=error_code
        )
        if done is None:
            found = await exports_table.get_export(connection, export_id)
            if found is None:
                raise ExportNotFound("no such export")
            return found.status
        action = "export.failed" if error_code is not None else "export.completed"
        details: dict[str, str | int | None] = {"rows": rows, "bytes": size, "error_code": error_code}
        await audit.record(connection, context.tenant_id, actor, action, target=(EXPORT, export_id), details=details)
    return done.status
