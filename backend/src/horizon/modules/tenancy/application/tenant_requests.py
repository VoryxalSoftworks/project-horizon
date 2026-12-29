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
from horizon.modules.tenancy.domain.errors import (
    TenantRequestNotFound,
    TenantRequestOpen,
    TenantRequestsFull,
    TenantSlugTaken,
)
from horizon.modules.tenancy.domain.tenant import valid_name, valid_slug
from horizon.modules.tenancy.domain.tenant_requests import OPEN_AT_MOST, Reason, RequestState, TenantRequest
from horizon.modules.tenancy.infrastructure import tenant_requests_table as table
from horizon.modules.tenancy.infrastructure.tenant_requests_table import LeaseLost
from horizon.modules.tenancy.infrastructure.tenants_table import select_by_slug

__all__ = [
    "LeaseLost",
    "forget_requests",
    "get_tenant_request",
    "list_tenant_requests",
    "request_lag",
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
        unfinished = last is not None and last.state == "failed" and last.name == name
        if tenant is not None and not (unfinished and tenant.name == name and tenant.status == "active"):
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


async def request_lag(unit_of_work: UnitOfWork) -> float:
    """Seconds since the oldest request that is due fell due; 0 when none is."""
    async with unit_of_work.engine.connect() as connection:
        return await table.oldest_due(connection)
