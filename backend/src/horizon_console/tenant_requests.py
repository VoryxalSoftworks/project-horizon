"""The console's routes for asking for a tenant (issue #550, ADR-0031).

This process creates no tenant and holds nothing that could. It records who asked for which slug and name, and shows how
that goes; the provisioner (`horizon.entrypoints.provisioner`), which nobody can call, reads the request and creates it.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field

from horizon.core.auditing import audited
from horizon.core.http.contract import raises
from horizon.core.http.pagination import CursorPage, PageParams, page_params
from horizon.modules.tenancy import api as tenancy
from horizon_console.identity import Caller, platform_admin
from horizon_console.routes import PREFIX, Database

router = APIRouter(prefix=PREFIX, dependencies=[Depends(platform_admin)])


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TenantRequestIn(_Model):
    slug: str = Field(
        max_length=40, description="3 to 40 lowercase letters, digits or hyphens, from a letter on; it never changes"
    )
    name: str = Field(max_length=200, description="The company's name")


class TenantRequestOut(_Model):
    id: UUID
    slug: str
    name: str
    requested_by: str = Field(description="The platform admin's id in the realm `horizon-platform`")
    requested_at: datetime
    state: tenancy.RequestState = Field(description="`waiting` and `creating` go on; `done` and `failed` are the end")
    reason: tenancy.Reason | None = Field(description="Why it failed, or why it still waits after an attempt")
    attempts: int
    next_attempt_at: datetime = Field(description="When a request that waits is taken next")
    ended_at: datetime | None
    late: bool = Field(description="It has been due for more than 5 minutes and nobody works on it")
    tenant_id: UUID | None = Field(
        description="The tenant that this request, or another for the same one, made; it may not be complete"
    )
    repeated_by: UUID | None = Field(description="The last request for the same slug and name, when it is a later one")

    @classmethod
    def of(cls, one: tenancy.TenantRequest) -> TenantRequestOut:
        return cls(
            id=one.id,
            slug=one.slug,
            name=one.name,
            requested_by=one.requested_by,
            requested_at=one.requested_at,
            state=one.state,
            reason=one.reason,
            attempts=one.attempts,
            next_attempt_at=one.next_attempt_at,
            ended_at=one.ended_at,
            late=one.late,
            tenant_id=one.tenant_id,
            repeated_by=one.repeated_by,
        )


@router.get("/tenant-requests")
@raises()
async def list_tenant_requests(
    database: Database, page: Annotated[PageParams, Depends(page_params)]
) -> CursorPage[TenantRequestOut]:
    """The requests that go on and those that ended in the last 90 days, the newest first."""
    found, cursor = await tenancy.list_tenant_requests(database, page)
    return CursorPage(items=[TenantRequestOut.of(one) for one in found], next_cursor=cursor)


@router.get("/tenant-requests/{request_id}")
@raises(tenancy.TenantRequestNotFound)
async def read_tenant_request(request_id: UUID, database: Database) -> TenantRequestOut:
    return TenantRequestOut.of(await tenancy.get_tenant_request(database, request_id))


@router.post("/tenant-requests", status_code=202)
@audited("tenant.requested")
@raises(
    tenancy.InvalidSlug,
    tenancy.InvalidTenantName,
    tenancy.TenantSlugTaken,
    tenancy.TenantRequestOpen,
    tenancy.TenantRequestsFull,
)
async def request_tenant(body: TenantRequestIn, actor: Caller, database: Database) -> TenantRequestOut:
    """Ask for a tenant. The same slug and name again answers the request that goes on. After one that failed it is a
    new request, which completes what the first left: there is never a second tenant. The tenant's log records who asked
    once there is a tenant; until then this request does."""
    return TenantRequestOut.of(await tenancy.request_tenant(database, slug=body.slug, name=body.name, actor=actor))
