"""The console's routes for support access (issue #551, ADR-0034): ask a tenant to let its data be seen, see the answer,
look, and end it.

Asking opens nothing: a tenant admin approves in the customers' app, and this process has no route and no grant for it.
Whoever asked is the only one who can look. Each look is in the tenant's log before it happens, and no answer is kept by
a browser or a proxy.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import date, datetime, time
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from horizon.core.auditing import audited
from horizon.core.errors import HorizonError
from horizon.core.http.contract import raises
from horizon.core.http.errors import InvalidCursor
from horizon.core.http.pagination import MAX_CURSOR, CursorPage, PageParams, page_params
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
    list_version: int | None = Field(
        description="Of an approved access: the version of the list of what support may see that the tenant admin "
        "approved. Each look below says since which version it is on the list"
    )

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
            list_version=access.covers,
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


class SupportPlanVersionOut(_Model):
    id: UUID
    scope: str
    version: int = Field(description="1, 2, 3… within the scope")
    name: str = Field(description="As the tenant wrote it, without what looks like an e-mail address")
    status: str = Field(description="draft, in_review, published, superseded or frozen")
    revision: int
    run_id: UUID = Field(description="The forecast run it was made of")
    based_on: UUID | None = Field(description="The earlier version whose edits it was made with")
    created_at: datetime
    submitted_at: datetime | None
    review_due_at: datetime | None = Field(description="The deadline of its demand review, when it has one")
    published_at: datetime | None
    freezes_at: datetime | None = Field(description="When a published version freezes by itself")
    superseded_at: datetime | None
    frozen_at: datetime | None


class SupportScheduleOut(_Model):
    scope: str
    every: str = Field(description="daily or weekly")
    weekday: int | None = Field(description="0 is Monday; only of a weekly one")
    at_time: time = Field(description="In `time_zone`")
    time_zone: str
    paused: bool
    created_at: datetime
    updated_at: datetime
    next_start_at: datetime | None = Field(description="Null while it is paused")
    failed_starts: int | None = Field(description="Starts that failed in a row, before any run was made")


class SupportSettingsOut(_Model):
    """What the tenant saved for all its data. Null where it saved nothing: the product's default applies."""

    referential_integrity: str | None = Field(description="warning or blocking: what a load with unknown codes gets")
    quality_changed_at: datetime | None
    a_share: float | None
    b_share: float | None
    x_limit: float | None
    y_limit: float | None
    service_levels: dict[str, float] | None = Field(description="By segment, such as `AX`")
    segmentation_changed_at: datetime | None
    lead_time_days: float | None = Field(description="For item-locations without one of their own, as the two below")
    lead_time_deviation_days: float | None
    review_days: float | None
    inventory_changed_at: datetime | None


class SupportAgentOut(_Model):
    id: UUID
    name: str = Field(description="As the tenant wrote it, without what looks like an e-mail address")
    status: str = Field(description="pending, active or revoked")
    version: str | None = Field(description="Of its program, as it reports it")
    created_at: datetime
    enrolment_expires_at: datetime | None = Field(description="Of a pending one: when its code stops working")
    certificate_expires_at: datetime | None
    last_seen_at: datetime | None
    revoked_at: datetime | None


class SupportMappingOut(_Model):
    id: UUID
    agent_id: UUID
    name: str = Field(description="As the tenant wrote it, without what looks like an e-mail address")
    dataset: str
    feeds: str = Field(description="The dataset, with its grain")
    status: str = Field(description="draft, active or paused")
    latest_version: int
    approved_version: int | None
    created_at: datetime
    run_version: int | None = Field(description="Of the last run, as the four below; null before the first")
    run_code: str | None = Field(description="`ok`, or why it sent nothing")
    run_database_code: str | None = Field(description="The database's own error number")
    ran_at: datetime | None
    read_through: date | None


class SupportMappingVersionOut(_Model):
    mapping_id: UUID
    version: int
    created_at: datetime
    approved_at: datetime | None
    definition: dict[str, Any] = Field(
        description="Tables, columns, grain and schedule. A filter has the number of its values and not the values, "
        "and a constant only says that it is one"
    )


class SupportWebhookOut(_Model):
    id: UUID
    host: str = Field(description="Of its address, whose rest is not shown")
    events: list[str]
    created_at: datetime
    failing_since: datetime | None
    disabled_at: datetime | None


class SupportDeliveryOut(_Model):
    id: UUID
    webhook_id: UUID
    event_id: UUID
    event_type: str
    event_at: datetime
    status: str = Field(description="pending, delivered or failed")
    attempts: int
    next_attempt_at: datetime | None = Field(description="Of a pending one")
    response_status: int | None = Field(description="The HTTP status of the last answer; null when none came")
    error_code: str | None
    created_at: datetime
    finished_at: datetime | None


async def _reader(access_id: UUID, context: Tenant, actor: Caller, database: Database) -> AsyncIterator[Reader]:
    yield Reader(database, context, access_id, actor)


Look = Annotated[Reader, Depends(_reader)]
Page = Annotated[PageParams, Depends(page_params)]
MOST = 50  # rows of a page: a version of a mapping has up to 16 KB


@raises(InvalidCursor)
async def _short_page(
    limit: int = Query(MOST, ge=1, le=MOST), cursor: str | None = Query(None, min_length=1, max_length=MAX_CURSOR)
) -> PageParams:
    return PageParams(limit=limit, cursor=cursor)


ShortPage = Annotated[PageParams, Depends(_short_page)]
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
_LATER = (*_LOOK, tenancy.SupportViewNotCovered)  # of what an access approved for an earlier list does not show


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


@router.get(ACCESS + "/plan-versions")
@audited("support_access.read")
@raises(*_LATER)
async def look_at_plan_versions(look: Look, page: ShortPage) -> CursorPage[SupportPlanVersionOut]:
    """The tenant's plan versions, the newest first: how each stands and when it moved, never its numbers.

    Since version 2 of the list."""
    found, cursor = await look.plan_versions(page)
    return CursorPage(items=[SupportPlanVersionOut.model_validate(dict(each)) for each in found], next_cursor=cursor)


@router.get(ACCESS + "/forecast-schedules")
@audited("support_access.read")
@raises(*_LATER)
async def look_at_forecast_schedules(look: Look, page: ShortPage) -> CursorPage[SupportScheduleOut]:
    """When the tenant's forecasts start by themselves, by scope.

    Since version 2 of the list."""
    found, cursor = await look.forecast_schedules(page)
    return CursorPage(items=[SupportScheduleOut.model_validate(dict(each)) for each in found], next_cursor=cursor)


@router.get(ACCESS + "/settings")
@audited("support_access.read")
@raises(*_LATER)
async def look_at_settings(look: Look) -> SupportSettingsOut:
    """How the tenant has loads checked, items classified and stock calculated.

    Since version 2 of the list."""
    return SupportSettingsOut.model_validate(dict(await look.settings()))


@router.get(ACCESS + "/agents")
@audited("support_access.read")
@raises(*_LATER)
async def look_at_agents(look: Look, page: ShortPage) -> CursorPage[SupportAgentOut]:
    """The tenant's Bridge Agents, the newest first.

    Since version 2 of the list."""
    found, cursor = await look.agents(page)
    return CursorPage(items=[SupportAgentOut.model_validate(dict(each)) for each in found], next_cursor=cursor)


@router.get(ACCESS + "/source-mappings")
@audited("support_access.read")
@raises(*_LATER)
async def look_at_source_mappings(look: Look, page: ShortPage) -> CursorPage[SupportMappingOut]:
    """Which table of the tenant's databases feeds which dataset, the newest first, and how the last run of each went.

    Since version 2 of the list."""
    found, cursor = await look.source_mappings(page)
    return CursorPage(items=[SupportMappingOut.model_validate(dict(each)) for each in found], next_cursor=cursor)


@router.get(ACCESS + "/source-mappings/{mapping_id}/versions")
@audited("support_access.read")
@raises(*_LATER)
async def look_at_source_mapping_versions(
    mapping_id: UUID, look: Look, page: ShortPage
) -> CursorPage[SupportMappingVersionOut]:
    """What each version of a mapping says, the newest first; empty when there is no such mapping. Since version 2 of
    the list."""
    found, cursor = await look.source_mapping_versions(mapping_id, page)
    items = [SupportMappingVersionOut.model_validate(dict(each)) for each in found]
    return CursorPage(items=items, next_cursor=cursor)


@router.get(ACCESS + "/webhooks")
@audited("support_access.read")
@raises(*_LATER)
async def look_at_webhooks(look: Look, page: ShortPage) -> CursorPage[SupportWebhookOut]:
    """The tenant's webhooks, the newest first.

    Since version 2 of the list."""
    found, cursor = await look.webhooks(page)
    return CursorPage(items=[SupportWebhookOut.model_validate(dict(each)) for each in found], next_cursor=cursor)


@router.get(ACCESS + "/webhook-deliveries")
@audited("support_access.read")
@raises(*_LATER)
async def look_at_webhook_deliveries(look: Look, page: ShortPage) -> CursorPage[SupportDeliveryOut]:
    """What was sent to the webhooks in the last 90 days, the newest first, without the content.

    Since version 2 of the list."""
    found, cursor = await look.webhook_deliveries(page)
    return CursorPage(items=[SupportDeliveryOut.model_validate(dict(each)) for each in found], next_cursor=cursor)
