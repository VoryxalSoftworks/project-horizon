"""Support access: asked for by a platform admin, answered by a tenant admin (issue #551, ADR-0034).

`ask`, `withdraw_or_end`, `record_read` and the reads without users are the console's side; `answer`, `end` and
`list_accesses` the tenant's; `lapse` the scheduler's. Each runs under its own database role, whose grants refuse the
others' steps. Every step is in the tenant's audit log, in its own transaction."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.pagination import PageParams
from horizon.core.ids import uuid7
from horizon.core.tenancy import TenantContext
from horizon.core.tenant_status import ACTIVE
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.tenancy.application.tenants import get_tenant
from horizon.modules.tenancy.domain.errors import (
    SupportAccessExists,
    SupportAccessNotFound,
    SupportAccessWrongState,
    SupportReadsUsed,
    SupportViewNotCovered,
    TenantNotActive,
)
from horizon.modules.tenancy.domain.support_access import (
    FIRST_LIST,
    MAX_READS,
    SINCE,
    SupportAccess,
    SupportAccessState,
)
from horizon.modules.tenancy.infrastructure import support_table as table

_TARGET = "support_access"
_GOING_ON = (SupportAccessState.WAITING, SupportAccessState.OPEN)


@asynccontextmanager
async def _step(unit_of_work: UnitOfWork, context: TenantContext) -> AsyncIterator[AsyncConnection]:
    """A transaction in which the database may find that the access moved on since it was read."""
    try:
        async with unit_of_work.transaction(context) as connection:
            yield connection
    except IntegrityError:
        raise SupportAccessWrongState("the access was answered, or ended, meanwhile") from None


async def _locked(connection: AsyncConnection, access_id: UUID, *, users: bool) -> SupportAccess:
    found = await table.find_access(connection, access_id, users=users, lock=True)
    if found is None:
        raise SupportAccessNotFound("no such support access")
    return found


# ---- the console's side ------------------------------------------------------------------------------------ #


async def ask(
    unit_of_work: UnitOfWork, context: TenantContext, *, reason: str, hours: int, actor: Actor
) -> SupportAccess:
    """Ask to see the tenant's data. Nothing opens until a tenant admin approves. Raises `TenantNotFound`,
    `TenantNotActive`, or `SupportAccessExists` while an earlier one of the same person waits or is open."""
    if (await get_tenant(unit_of_work, context)).status != ACTIVE:
        raise TenantNotActive("a tenant that is being closed cannot be looked at")
    access_id = uuid7()
    async with unit_of_work.transaction(context) as connection:
        await table.lock_requests(connection, context.tenant_id)
        if any(each.state in _GOING_ON for each in await table.unfinished_of(connection, actor.id)):
            raise SupportAccessExists("an earlier request of yours waits or is open")
        await table.insert_access(
            connection, context.tenant_id, access_id, requested_by=actor.id, reason=reason, hours=hours
        )
        target = (_TARGET, access_id)
        details = {"hours": hours}
        await record(connection, context.tenant_id, actor, "support_access.requested", target=target, details=details)
    return await read_access(unit_of_work, context, access_id)


async def read_access(unit_of_work: UnitOfWork, context: TenantContext, access_id: UUID) -> SupportAccess:
    """As the console sees it: without the ids of the tenant's users."""
    async with unit_of_work.transaction(context) as connection:
        found = await table.find_access(connection, access_id, users=False)
    if found is None:
        raise SupportAccessNotFound("no such support access")
    return found


async def list_accesses_for_platform(
    unit_of_work: UnitOfWork, context: TenantContext, page: PageParams
) -> tuple[list[SupportAccess], str | None]:
    async with unit_of_work.transaction(context) as connection:
        return await table.page_of_accesses(connection, page, users=False)


async def withdraw_or_end(
    unit_of_work: UnitOfWork, context: TenantContext, access_id: UUID, *, actor: Actor
) -> SupportAccess:
    """The person who asked takes the request back, or ends the access. Raises `SupportAccessNotFound`, also for one
    that somebody else asked for, and `SupportAccessWrongState` when it is over."""
    async with _step(unit_of_work, context) as connection:
        found = await _locked(connection, access_id, users=False)
        if found.requested_by != actor.id:
            raise SupportAccessNotFound("no such support access of yours")
        if found.state not in _GOING_ON:
            raise SupportAccessWrongState("the access is over")
        await table.take_step(connection, access_id, ended_by_platform=actor.id)
        waited = found.state is SupportAccessState.WAITING
        await record(
            connection,
            context.tenant_id,
            actor,
            "support_access.withdrawn" if waited else "support_access.ended",
            target=(_TARGET, access_id),
            details={} if waited else {"by": "platform", "reads": found.reads},
        )
    return await read_access(unit_of_work, context, access_id)


async def record_read(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    access_id: UUID,
    view: str,
    item: UUID | None,
    *,
    actor: Actor,
    series: str | None = None,
) -> UUID:
    """Write into the tenant's log that the platform admin reads `view`, or one item of it, or one `series` of
    the item by its id, and return the event's id.
    It is committed when this returns: a view answers only to a later transaction that names it. Raises
    `TenantNotFound`, `TenantNotActive`, `SupportAccessNotFound`, `SupportAccessWrongState` when the access is not open,
    `SupportViewNotCovered` when it was approved for a list without this view, and `SupportReadsUsed`. A read that is
    refused is not recorded."""
    if (await get_tenant(unit_of_work, context)).status != ACTIVE:
        raise TenantNotActive("a tenant that is being closed cannot be looked at")
    async with _step(unit_of_work, context) as connection:
        found = await _locked(connection, access_id, users=False)
        if found.requested_by != actor.id:
            raise SupportAccessNotFound("no such support access of yours")
        if found.state is not SupportAccessState.OPEN:
            raise SupportAccessWrongState("the access is not open")
        if found.list_version < SINCE[view]:
            raise SupportViewNotCovered("the access was approved before this was on the list")
        if found.reads >= MAX_READS:
            raise SupportReadsUsed(f"an access has at most {MAX_READS} reads")
        await table.take_step(connection, access_id, reads=found.reads + 1)
        details = {"view": view}
        if item is not None:
            details["item"] = str(item)
        if series is not None:
            details["series"] = series
        return await record(
            connection,
            context.tenant_id,
            actor,
            "support_access.read",
            target=(_TARGET, access_id),
            details=details,
        )


# ---- the tenant's side ------------------------------------------------------------------------------------- #


async def list_accesses(
    unit_of_work: UnitOfWork, context: TenantContext, page: PageParams
) -> tuple[list[SupportAccess], str | None]:
    async with unit_of_work.transaction(context) as connection:
        return await table.page_of_accesses(connection, page, users=True)


async def _read_as_tenant(unit_of_work: UnitOfWork, context: TenantContext, access_id: UUID) -> SupportAccess:
    async with unit_of_work.transaction(context) as connection:
        found = await table.find_access(connection, access_id, users=True)
    if found is None:
        raise SupportAccessNotFound("no such support access")
    return found


async def answer(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    access_id: UUID,
    *,
    approve: bool,
    actor: Actor,
    list_version: int = FIRST_LIST,
) -> SupportAccess:
    """A tenant admin approves or declines a request, once. Its time starts at the approval, which is for the list of
    things to see that the admin was shown, `list_version`: without one, for the first and shortest. Raises
    `SupportAccessNotFound`, or `SupportAccessWrongState` when it does not wait for an answer."""
    if actor.user_id is None:
        raise ValueError("only a user of the tenant answers")
    async with _step(unit_of_work, context) as connection:
        found = await _locked(connection, access_id, users=True)
        if found.state is not SupportAccessState.WAITING:
            raise SupportAccessWrongState("the request does not wait for an answer")
        if approve:
            step: dict[str, object] = {"answer": "approved", "list_version": list_version}
        else:
            step = {"answer": "declined"}
        await table.take_step(connection, access_id, answered_by=actor.user_id, **step)
        await record(
            connection,
            context.tenant_id,
            actor,
            "support_access.approved" if approve else "support_access.declined",
            target=(_TARGET, access_id),
            details={"hours": found.hours, "list_version": list_version} if approve else {},
        )
    return await _read_as_tenant(unit_of_work, context, access_id)


async def end(unit_of_work: UnitOfWork, context: TenantContext, access_id: UUID, *, actor: Actor) -> SupportAccess:
    """A tenant admin ends an open access: the next read is refused. Raises `SupportAccessNotFound`, or
    `SupportAccessWrongState` when it is not open."""
    if actor.user_id is None:
        raise ValueError("only a user of the tenant ends it for the tenant")
    async with _step(unit_of_work, context) as connection:
        found = await _locked(connection, access_id, users=True)
        if found.state is not SupportAccessState.OPEN:
            raise SupportAccessWrongState("the access is not open")
        await table.take_step(connection, access_id, ended_by_user=actor.user_id)
        details: dict[str, str | int | None] = {"by": "tenant", "reads": found.reads}
        await record(
            connection, context.tenant_id, actor, "support_access.ended", target=(_TARGET, access_id), details=details
        )
    return await _read_as_tenant(unit_of_work, context, access_id)


# ---- the scheduler's side ---------------------------------------------------------------------------------- #


async def lapse(unit_of_work: UnitOfWork, context: TenantContext, item_id: str) -> datetime | None:
    """The scheduler's starter for a `support-access` row: write the end of an access, or of a request nobody answered,
    into the log. The access itself ended at its time, whenever this runs. Returns when to look again, None when there
    is nothing left to write."""
    try:
        access_id = UUID(item_id)
    except ValueError:
        return None  # not a row that the table's trigger makes: drop it
    async with unit_of_work.transaction(context) as connection:
        found = await table.find_access(connection, access_id, users=True, lock=True)
        if found is None or found.ended_at is not None:
            return None
        if found.state in _GOING_ON:  # looked at early
            return found.ends_at or found.answer_by
        await table.take_step(connection, access_id, lapsed=True)
        unanswered = found.ends_at is None
        await record(
            connection,
            context.tenant_id,
            Actor.system(f"{_TARGET}:{access_id}"),
            "support_access.unanswered" if unanswered else "support_access.ended",
            target=(_TARGET, access_id),
            details={} if unanswered else {"by": "time", "reads": found.reads},
        )
    return None
