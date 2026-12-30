"""Requests for a tenant (issue #550, ADR-0031): the console records one, and the provisioner carries it out.

The console holds nothing that creates a tenant. A request says a slug and a name, and who asked. The provisioner checks
both again, since it does not trust the console, and creates the tenant with `create_tenant`, which a repeat completes.
"""

from __future__ import annotations

from uuid import UUID

from horizon.core.http.pagination import PageParams
from horizon.core.ids import uuid7
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.tenancy.application.organizations import OrganizationDirectory
from horizon.modules.tenancy.application.tenants import CreateKey, create_tenant
from horizon.modules.tenancy.domain.errors import (
    TenantRequestNotFound,
    TenantRequestOpen,
    TenantRequestsFull,
    TenantSlugTaken,
)
from horizon.modules.tenancy.domain.tenant import Tenant, valid_name, valid_slug
from horizon.modules.tenancy.domain.tenant_requests import OPEN_AT_MOST, Backlog, Reason, RequestState, TenantRequest
from horizon.modules.tenancy.infrastructure import tenant_requests_table as table
from horizon.modules.tenancy.infrastructure.tenant_requests_table import LeaseLost
from horizon.modules.tenancy.infrastructure.tenants_table import select_by_slug

__all__ = [
    "LeaseLost",
    "create_requested",
    "forget_requests",
    "get_tenant_request",
    "list_tenant_requests",
    "request_backlog",
    "request_tenant",
    "settle_request",
    "take_request",
]


async def request_tenant(unit_of_work: UnitOfWork, *, slug: str, name: str, actor: Actor) -> TenantRequest:
    """Record that `actor` asks for a tenant. The same slug and name as a request that has not ended is that request,
    whoever asked. After one that failed it is a new one, which completes what the first left, a tenant included.

    Raises InvalidSlug, InvalidTenantName, TenantSlugTaken, TenantRequestOpen (the slug is asked for with another name)
    or TenantRequestsFull."""
    slug, name = valid_slug(slug), valid_name(name)
    async with unit_of_work.engine.begin() as connection:
        await table.lock_requests(connection)
        last = await table.last_of_slug(connection, slug)
        if last is not None and last.ended_at is None:
            if last.name != name:
                raise TenantRequestOpen("somebody asked for this slug with another name")
            return last
        tenant = await select_by_slug(connection, slug)
        if tenant is not None:
            failed = last is not None and last.state == "failed" and last.name == name
            made = await table.was_made(connection, slug, name)
            if not (failed and made and tenant.name == name and tenant.status == "active"):
                raise TenantSlugTaken("another tenant has this slug")
        if await table.count_open(connection) >= OPEN_AT_MOST:
            raise TenantRequestsFull(f"{OPEN_AT_MOST} requests wait: ask again once one has ended")
        return await table.insert_request(connection, uuid7(), slug, name, actor.id)


async def list_tenant_requests(unit_of_work: UnitOfWork, page: PageParams) -> tuple[list[TenantRequest], str | None]:
    """One page of the requests of the last 90 days and those that wait, the newest first."""
    async with unit_of_work.engine.connect() as connection:
        return await table.select_requests(connection, page)


async def get_tenant_request(unit_of_work: UnitOfWork, request_id: UUID) -> TenantRequest:
    async with unit_of_work.engine.connect() as connection:
        found = await table.select_request(connection, request_id)
    if found is None:
        raise TenantRequestNotFound("no request has this id")
    return found


async def take_request(unit_of_work: UnitOfWork) -> TenantRequest | None:
    """The next request to carry out, leased to the caller for one attempt; None when none is due."""
    async with unit_of_work.engine.begin() as connection:
        return await table.take_request(connection)


async def create_requested(
    unit_of_work: UnitOfWork, request: TenantRequest, *, organizations: OrganizationDirectory, create_key: CreateKey
) -> Tenant:
    """The tenant of a request that was taken: created, or found when this request, or an earlier one for the same slug
    and name, made it. A tenant that anybody else made is not touched: TenantSlugTaken. Raises what `create_tenant`
    does."""
    tenant = await create_tenant(
        unit_of_work,
        slug=request.slug,
        name=request.name,
        actor=Actor.platform_admin(request.requested_by),
        organizations=organizations,
        create_key=create_key,
        details={"request": str(request.id)},
        also=lambda connection: table.mark_made(connection, request.id),
    )
    async with unit_of_work.engine.connect() as connection:
        if not await table.was_made(connection, request.slug, request.name):
            raise TenantSlugTaken("a tenant that no request made has this slug")
    return tenant


async def settle_request(
    unit_of_work: UnitOfWork, request: TenantRequest, reason: Reason | None, context: TenantContext | None
) -> RequestState:
    """Say how the attempt went: done, or the `reason` it did not work, after which it waits for the next or failed.
    `context` is the tenant's, once it exists: its log then has the request, with who asked, in the transaction that
    ends it, so once. Raises LeaseLost."""
    if context is None:
        async with unit_of_work.engine.begin() as connection:
            return await table.settle_request(connection, request, reason)
    async with unit_of_work.transaction(context) as connection:
        state = await table.settle_request(connection, request, reason)
        if state != "waiting":
            await record(
                connection,
                context.tenant_id,
                Actor.platform_admin(request.requested_by),
                "tenant.requested",
                target=("tenant_request", request.id),
                details={"requested_at": request.requested_at.isoformat(), "outcome": state},
            )
        return state


async def forget_requests(unit_of_work: UnitOfWork) -> int:
    """Delete requests that ended 90 days ago, some at a time; how many."""
    async with unit_of_work.engine.begin() as connection:
        return await table.forget_requests(connection)


async def request_backlog(unit_of_work: UnitOfWork) -> Backlog:
    """How long the requests that have not ended wait."""
    async with unit_of_work.engine.connect() as connection:
        return await table.select_backlog(connection)
