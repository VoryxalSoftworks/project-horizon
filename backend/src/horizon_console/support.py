"""The console's routes for support access (issue #551, ADR-0034): ask a tenant to let its data be seen, see the answer,
look, and end it.

Asking opens nothing: a tenant admin approves in the customers' app, and this process has no route and no grant for it.
Whoever asked is the only one who can look. Each look is in the tenant's log before it happens, and no answer is kept by
a browser or a proxy.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import date, datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from horizon.core.auditing import audited
from horizon.core.errors import HorizonError
from horizon.core.http.contract import raises
from horizon.core.http.pagination import CursorPage, PageParams, page_params
from horizon.modules.tenancy import api as tenancy
from horizon_console.identity import Caller, Tenant, platform_admin
from horizon_console.routes import PREFIX, Database
from horizon_console.support_reads import Reader


async def _not_stored(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(prefix=PREFIX, dependencies=[Depends(platform_admin), Depends(_not_stored)])

Reason = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=tenancy.MIN_REASON, max_length=tenancy.MAX_REASON),
    # No control character but a line break: the tenant's admins read it.
    StringConstraints(pattern=r"^[^\x00-\x09\x0b-\x1f\x7f]*$"),
]


class SupportItemNotFound(HorizonError):
    """The tenant has no such run or report."""

    code = "support_item_not_found"
    status = 404
    title = "Not found in the tenant"


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SupportAccessIn(_Model):
    reason: Reason = Field(description="Why. The tenant's admins read it before they answer")
    hours: int = Field(ge=1, le=tenancy.MAX_HOURS, description="How long, from the approval")


class SupportAccessOut(_Model):
    id: UUID
    requested_by: str = Field(description="The platform admin's id in the realm `horizon-platform`")
    mine: bool = Field(description="Whether the caller asked for it. Nobody else can look or end it")
    reason: str
    hours: int
    state: tenancy.SupportAccessState
    requested_at: datetime
    answer_by: datetime = Field(description="When a request that nobody answered ends")
    answered_at: datetime | None
    ends_at: datetime | None = Field(description="Of an approved access: when it ends by itself")
    ended_at: datetime | None = Field(description="When it ended, however it did")
    ended_by: tenancy.EndedBy | None = Field(description="What ended an access that was open")
    reads: int
    max_reads: int

    @classmethod
    def of(cls, access: tenancy.SupportAccess, caller: str) -> SupportAccessOut:
        return cls(
            id=access.id,
            requested_by=access.requested_by,
            mine=access.requested_by == caller,
            reason=access.reason,
            hours=access.hours,
            state=access.state,
            requested_at=access.requested_at,
            answer_by=access.answer_by,
            answered_at=access.answered_at,
            ends_at=access.ends_at,
            ended_at=access.over_at,
            ended_by=access.ended_by,
            reads=access.reads,
            max_reads=tenancy.MAX_READS,
        )


class SupportRunOut(_Model):
    id: UUID
    scope: str
    status: str = Field(description="running, completed, failed or cancelled")
    error_code: str | None = Field(description="Why it failed")
    as_of: date
    horizon: int = Field(description="Periods ahead")
    snapshot_id: UUID = Field(description="The demand history it read")
    inventory_snapshot_id: UUID | None
    code_version: str
    created_at: datetime
    finished_at: datetime | None
    published_at: datetime | None


class SupportRunDetailOut(SupportRunOut):
    configuration: dict[str, Any] = Field(description="The settings of the run")


class SupportLoadOut(_Model):
    id: UUID = Field(description="The upload")
    filename: str
    file_format: str
    size: int = Field(description="Bytes")
    status: str = Field(description="awaiting_file, inspected or rejected")
    rejection: str | None = Field(description="Why the file was refused")
    created_at: datetime
    batch_id: UUID | None = Field(description="Its ingestion; null: nobody has started it")
    dataset: str | None
    batch_status: str | None
    rows: int | None
    problems: list[dict[str, Any]] | None = Field(description="Rules that rows broke, with counts and row numbers")
    window_first: date | None
    window_last: date | None
    batch_created_at: datetime | None
    batch_finished_at: datetime | None


class SupportQualityOut(_Model):
    batch_id: UUID
    grain: dict[str, Any] | None
    rows: int
    findings: list[dict[str, Any]] = Field(description="Each with its rule, severity, column, count and first rows")
    totals: dict[str, Any] | None = Field(description="Of all series, without naming one")
    created_at: datetime


async def _reader(access_id: UUID, context: Tenant, actor: Caller, database: Database) -> AsyncIterator[Reader]:
    yield Reader(database, context, access_id, actor)


Look = Annotated[Reader, Depends(_reader)]
Page = Annotated[PageParams, Depends(page_params)]
ACCESSES = "/tenants/{tenant_id}/support-accesses"
ACCESS = ACCESSES + "/{access_id}"


@router.get(ACCESSES)
@raises(tenancy.TenantNotFound)
async def list_support_accesses(
    context: Tenant, actor: Caller, database: Database, page: Page
) -> CursorPage[SupportAccessOut]:
    """Every access that somebody of the team asked for, the newest first."""
    await tenancy.get_tenant(database, context)  # 404 for a tenant that does not exist
    found, cursor = await tenancy.list_support_accesses_for_platform(database, context, page)
    return CursorPage(items=[SupportAccessOut.of(each, actor.id) for each in found], next_cursor=cursor)


@router.post(ACCESSES, status_code=201)
@audited("support_access.requested")
@raises(tenancy.TenantNotFound, tenancy.TenantNotActive, tenancy.SupportAccessExists)
async def ask_for_support_access(
    body: SupportAccessIn, context: Tenant, actor: Caller, database: Database
) -> SupportAccessOut:
    """Ask the tenant's admins. They are told at once, and nothing opens until one of them approves."""
    access = await tenancy.ask_for_support_access(database, context, reason=body.reason, hours=body.hours, actor=actor)
    return SupportAccessOut.of(access, actor.id)


@router.get(ACCESS)
@raises(tenancy.SupportAccessNotFound)
async def read_support_access(access_id: UUID, context: Tenant, actor: Caller, database: Database) -> SupportAccessOut:
    return SupportAccessOut.of(await tenancy.read_support_access(database, context, access_id), actor.id)


@router.post(ACCESS + ":end")
@audited("support_access.withdrawn", "support_access.ended")
@raises(tenancy.SupportAccessNotFound, tenancy.SupportAccessWrongState)
async def end_support_access(access_id: UUID, context: Tenant, actor: Caller, database: Database) -> SupportAccessOut:
    """Take a request back, or end an access that is no longer needed. Only who asked for it can."""
    access = await tenancy.end_support_access_for_platform(database, context, access_id, actor=actor)
    return SupportAccessOut.of(access, actor.id)


_LOOK = (
    tenancy.TenantNotFound,
    tenancy.TenantNotActive,
    tenancy.SupportAccessNotFound,
    tenancy.SupportAccessWrongState,
    tenancy.SupportReadsUsed,
)


@router.get(ACCESS + "/forecast-runs")
@audited("support_access.read")
@raises(*_LOOK)
async def look_at_forecast_runs(look: Look, page: Page) -> CursorPage[SupportRunOut]:
    """The tenant's forecast runs, the newest first."""
    found, cursor = await look.forecast_runs(page)
    return CursorPage(items=[SupportRunOut.model_validate(dict(each)) for each in found], next_cursor=cursor)


@router.get(ACCESS + "/forecast-runs/{run_id}")
@audited("support_access.read")
@raises(*_LOOK, SupportItemNotFound)
async def look_at_forecast_run(run_id: UUID, look: Look) -> SupportRunDetailOut:
    """One forecast run, with its settings."""
    found = await look.forecast_run(run_id)
    if found is None:
        raise SupportItemNotFound("the tenant has no such forecast run")
    return SupportRunDetailOut.model_validate(dict(found))


@router.get(ACCESS + "/data-loads")
@audited("support_access.read")
@raises(*_LOOK)
async def look_at_data_loads(look: Look, page: Page) -> CursorPage[SupportLoadOut]:
    """The files the tenant sent and what became of each, the newest first."""
    found, cursor = await look.data_loads(page)
    return CursorPage(items=[SupportLoadOut.model_validate(dict(each)) for each in found], next_cursor=cursor)


@router.get(ACCESS + "/quality-reports/{batch_id}")
@audited("support_access.read")
@raises(*_LOOK, SupportItemNotFound)
async def look_at_quality_report(batch_id: UUID, look: Look) -> SupportQualityOut:
    """What the checks found in one load: rules, counts and row numbers, never a value."""
    found = await look.quality_report(batch_id)
    if found is None:
        raise SupportItemNotFound("the load has no quality report")
    return SupportQualityOut.model_validate(dict(found))
