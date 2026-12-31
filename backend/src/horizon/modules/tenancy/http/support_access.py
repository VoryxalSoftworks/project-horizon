"""HTTP routes of support access for the tenant (issue #551, ADR-0034): what the Horizon team asked for, and a tenant
admin's answer. The team asks in the internal admin console, never here.

`support_access.manage` for all of them, which only `tenant-admin` has and an API key cannot be given. The tenant comes
only from the verified access token."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import Body, Depends
from pydantic import BaseModel, ConfigDict, Field

from horizon.core.auditing import audited
from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.idempotency import not_idempotent
from horizon.core.http.identity import Identity
from horizon.core.http.pagination import CursorPage, PageParams, page_params
from horizon.core.http.permissions import require_permission
from horizon.core.http.resources import Database
from horizon.core.permissions import Permission
from horizon.modules.audit.api import Caller
from horizon.modules.tenancy.application import support_access as service
from horizon.modules.tenancy.domain.errors import SupportAccessNotFound, SupportAccessWrongState
from horizon.modules.tenancy.domain.support_access import (
    FIRST_LIST,
    LIST_VERSION,
    EndedBy,
    SupportAccess,
    SupportAccessState,
)

router = api_router(tags=["tenancy"])

MANAGE = Depends(require_permission(Permission.SUPPORT_ACCESS_MANAGE))
ONCE = Depends(not_idempotent("each step is taken once: a repeated one answers 409"))


class SupportApprovalIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    list_version: int = Field(
        default=FIRST_LIST,
        ge=FIRST_LIST,
        le=LIST_VERSION,
        description="The version of the list of what support may see that the admin was shown. 1: forecast runs, data "
        "loads and their quality reports. 2: also plan versions, forecast schedules, settings, agents, source "
        "mappings, webhooks and their deliveries. 3: also the numbers of forecasts and plans, of every series",
    )


class SupportAccessOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID = Field(description="Also the `target_id` of its events in `GET /v1/audit-events`")
    requested_by: str = Field(description="The id of the person of the Horizon team, in their own realm")
    reason: str
    hours: int = Field(description="How long it lasts from the approval, 1 to 4")
    state: SupportAccessState
    requested_at: datetime
    answer_by: datetime = Field(description="When a request that nobody answered ends")
    answered_at: datetime | None
    answered_by: str | None = Field(description="The user who approved or declined it")
    ends_at: datetime | None = Field(description="Of an approved access: when it ends by itself")
    ended_at: datetime | None = Field(description="When it ended, however it did")
    ended_by: EndedBy | None = Field(description="What ended an access that was open")
    reads: int = Field(description="How often the Horizon team looked. Each time is in the audit log")
    list_version: int | None = Field(
        description="Of an approved access: the version of the list of what support may see (`:approve`)"
    )

    @classmethod
    def of(cls, access: SupportAccess) -> SupportAccessOut:
        return cls(
            id=access.id,
            requested_by=access.requested_by,
            reason=access.reason,
            hours=access.hours,
            state=access.state,
            requested_at=access.requested_at,
            answer_by=access.answer_by,
            answered_at=access.answered_at,
            answered_by=access.answered_by,
            ends_at=access.ends_at,
            ended_at=access.over_at,
            ended_by=access.ended_by,
            reads=access.reads,
            list_version=access.covers,
        )


@router.get("/support-accesses", dependencies=[MANAGE])
@raises()
async def list_support_accesses(
    identity: Identity, database: Database, page: Annotated[PageParams, Depends(page_params)]
) -> CursorPage[SupportAccessOut]:
    """Every access the Horizon team asked for: waiting, open and past ones, the newest first."""
    found, cursor = await service.list_accesses(database, identity.tenant, page)
    return CursorPage(items=[SupportAccessOut.of(each) for each in found], next_cursor=cursor)


@router.post("/support-accesses/{access_id}:approve", dependencies=[MANAGE, ONCE])
@audited("support_access.approved")
@raises(SupportAccessNotFound, SupportAccessWrongState)
async def approve_support_access(
    access_id: UUID,
    identity: Identity,
    actor: Caller,
    database: Database,
    body: Annotated[SupportApprovalIn | None, Body()] = None,
) -> SupportAccessOut:
    """Let the person who asked look at what the list names, read-only, from now on for the hours asked for. Name the
    `list_version` that the admin was shown: without it, the approval is for the first list. Each look is in the audit
    log, and any tenant admin can end it at once."""
    shown = FIRST_LIST if body is None else body.list_version
    approved = await service.answer(database, identity.tenant, access_id, approve=True, actor=actor, list_version=shown)
    return SupportAccessOut.of(approved)


@router.post("/support-accesses/{access_id}:decline", dependencies=[MANAGE, ONCE])
@audited("support_access.declined")
@raises(SupportAccessNotFound, SupportAccessWrongState)
async def decline_support_access(
    access_id: UUID, identity: Identity, actor: Caller, database: Database
) -> SupportAccessOut:
    """Refuse the request. Nothing was shown, and nothing will be."""
    return SupportAccessOut.of(await service.answer(database, identity.tenant, access_id, approve=False, actor=actor))


@router.post("/support-accesses/{access_id}:end", dependencies=[MANAGE, ONCE])
@audited("support_access.ended")
@raises(SupportAccessNotFound, SupportAccessWrongState)
async def end_support_access(
    access_id: UUID, identity: Identity, actor: Caller, database: Database
) -> SupportAccessOut:
    """End an open access now: the next read is refused."""
    return SupportAccessOut.of(await service.end(database, identity.tenant, access_id, actor=actor))
