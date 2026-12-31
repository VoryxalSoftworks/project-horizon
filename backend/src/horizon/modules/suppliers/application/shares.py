"""What a supplier gets, and the copies of a published plan that are sent to it: the API's side (issue #145, ADR-0036).

A copy is prepared by the worker, looked at by a planner, and sent. Nothing leaves without a person, since a number that
was read cannot be taken back. Every change is made under the tenant's lock, after which the rows are read again."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.pagination import PageParams
from horizon.core.http.preconditions import Precondition
from horizon.core.ids import uuid7
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.suppliers.application.suppliers import in_use
from horizon.modules.suppliers.domain.errors import (
    SupplierCopyNotFound,
    SupplierCopyOutdated,
    SupplierCopyWrongState,
    SupplierLimitReached,
    SupplierPlanNotFound,
    SupplierShareNotFound,
)
from horizon.modules.suppliers.domain.suppliers import (
    MAX_SHARES,
    MAX_TENANT_LINES,
    Copy,
    CopyLine,
    CopyStatus,
    PublishedPlan,
    Share,
    ShareItem,
    ShareTerms,
)
from horizon.modules.suppliers.infrastructure import tables

SHARE, COPY = "supplier_share", "supplier_copy"  # the audit targets' types
# The plan of a scope that was published last, all its edits applied; None without one. The planning module has it.
FindPlan = Callable[[TenantContext, str], Awaitable[PublishedPlan | None]]


async def list_shares(
    unit_of_work: UnitOfWork, context: TenantContext, page: PageParams, supplier_id: UUID | None
) -> tuple[list[Share], str | None]:
    async with unit_of_work.transaction(context) as connection:
        return await tables.list_shares(connection, page, supplier_id)


async def get_share(unit_of_work: UnitOfWork, context: TenantContext, share_id: UUID) -> tuple[Share, list[ShareItem]]:
    """Raises SupplierShareNotFound."""
    async with unit_of_work.transaction(context) as connection:
        share = await tables.get_share(connection, share_id)
        if share is None:
            raise SupplierShareNotFound("no such share")
        return share, await tables.read_items(connection, share_id)


async def create_share_in(
    connection: AsyncConnection, context: TenantContext, supplier_id: UUID, terms: ShareTerms, *, actor: Actor
) -> Share:
    """Raises InvalidSupplierShare, SupplierNotFound or SupplierLimitReached."""
    terms.check()
    await tables.lock_suppliers(connection, context.tenant_id)
    await in_use(connection, supplier_id)
    if await tables.count_shares(connection, supplier_id) >= MAX_SHARES:
        raise SupplierLimitReached(f"a supplier has at most {MAX_SHARES} shares")
    await _room(connection, terms)
    share_id = uuid7()
    await tables.insert_share(connection, context.tenant_id, share_id, supplier_id, terms, actor.id)
    await _record_share(connection, context, "supplier_share.created", share_id, supplier_id, terms, actor)
    return await _share(connection, share_id)


async def replace_share(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    share_id: UUID,
    terms: ShareTerms,
    *,
    expected: Precondition,
    actor: Actor,
) -> Share:
    """What was sent stays as it is, until a copy of the new terms is sent. Raises SupplierShareNotFound,
    PreconditionFailed, InvalidSupplierShare or SupplierLimitReached."""
    terms.check()
    async with unit_of_work.transaction(context) as connection:
        await tables.lock_suppliers(connection, context.tenant_id)
        share = await _share(connection, share_id)
        expected.check(share.tag)
        await _room(connection, terms, but=share_id)
        await tables.replace_share(connection, context.tenant_id, share, terms, actor.id)
        await _record_share(connection, context, "supplier_share.changed", share_id, share.supplier_id, terms, actor)
        return await _share(connection, share_id)


async def end_share(unit_of_work: UnitOfWork, context: TenantContext, share_id: UUID, *, actor: Actor) -> None:
    """End it, and withdraw what was sent of it. Raises SupplierShareNotFound."""
    async with unit_of_work.transaction(context) as connection:
        await tables.lock_suppliers(connection, context.tenant_id)
        share = await _share(connection, share_id)
        await tables.end_share(connection, share_id, actor.id)
        details = {"supplier_id": str(share.supplier_id)}
        await record(
            connection, context.tenant_id, actor, "supplier_share.ended", target=(SHARE, share_id), details=details
        )


# ---- copies ----------------------------------------------------------------------------------------------- #


async def plans_of(
    unit_of_work: UnitOfWork, context: TenantContext, share_ids: Sequence[UUID], find_plan: FindPlan
) -> dict[str, PublishedPlan]:
    """The published plan of each scope that these shares take. Raises SupplierShareNotFound or SupplierPlanNotFound."""
    async with unit_of_work.transaction(context) as connection:
        found = await tables.shares_of(connection, share_ids)
    if len(found) != len(set(share_ids)):
        raise SupplierShareNotFound("one of these shares is not in use")
    plans = {}
    for scope in sorted({share.scope for share in found.values()}):
        plan = await find_plan(context, scope)
        if plan is None:
            raise SupplierPlanNotFound("a share takes a plan of which no version is published")
        plans[scope] = plan
    return plans


async def prepare_in(
    connection: AsyncConnection,
    context: TenantContext,
    share_ids: Sequence[UUID],
    plans: Mapping[str, PublishedPlan],
    *,
    actor: Actor,
) -> list[tuple[UUID, UUID]]:
    """Ask the worker for a copy of each share: the ids of the copies and of their shares. One that waited to be sent
    makes room. Raises SupplierShareNotFound, or SupplierCopyOutdated for a share that changed meanwhile."""
    await tables.lock_suppliers(connection, context.tenant_id)
    found = await tables.shares_of(connection, share_ids)
    if len(found) != len(set(share_ids)):
        raise SupplierShareNotFound("one of these shares is not in use")
    rows = []
    for share_id in dict.fromkeys(share_ids):
        share = found[share_id]
        plan = plans.get(share.scope)
        if plan is None:
            raise SupplierCopyOutdated("a share changed meanwhile: ask again")
        rows.append(
            {
                "tenant_id": context.tenant_id,
                "id": uuid7(),
                "share_id": share.id,
                "supplier_id": share.supplier_id,
                "share_revision": share.revision,
                "name": share.name,
                "by_location": share.by_location,
                "plan_version_id": plan.version_id,
                "plan_published_at": plan.published_at,
                "edits_seq": plan.edits_seq,
                "requested_by": actor.id,
            }
        )
    await tables.replace_coming(connection, list(found), actor.id)
    await tables.insert_copies(connection, rows)
    asked = [(UUID(str(row["id"])), UUID(str(row["share_id"]))) for row in rows]
    for copy_id, share_id in asked:
        await _record_copy(connection, context, "supplier_copy.requested", copy_id, found[share_id].supplier_id, actor)
    return asked


async def get_copy(unit_of_work: UnitOfWork, context: TenantContext, copy_id: UUID) -> Copy:
    """Raises SupplierCopyNotFound."""
    async with unit_of_work.transaction(context) as connection:
        return await _copy(connection, copy_id)


async def list_copies(
    unit_of_work: UnitOfWork, context: TenantContext, share_id: UUID, page: PageParams
) -> tuple[list[Copy], str | None]:
    async with unit_of_work.transaction(context) as connection:
        if await tables.get_share(connection, share_id) is None:
            raise SupplierShareNotFound("no such share")
        return await tables.list_copies(connection, page, share_id)


async def list_lines(
    unit_of_work: UnitOfWork, context: TenantContext, copy_id: UUID, page: PageParams
) -> tuple[list[CopyLine], str | None]:
    """What the supplier sees or will see. None once they were deleted. Raises SupplierCopyNotFound."""
    async with unit_of_work.transaction(context) as connection:
        await _copy(connection, copy_id)
        return await tables.read_lines(connection, copy_id, page)


async def send(
    unit_of_work: UnitOfWork, context: TenantContext, copy_ids: Sequence[UUID], find_plan: FindPlan, *, actor: Actor
) -> list[Copy]:
    """Let the suppliers read these copies, all or none. Each has to say what its share and the published plan say now.
    Raises SupplierCopyNotFound, SupplierCopyWrongState or SupplierCopyOutdated."""
    async with unit_of_work.transaction(context) as connection:
        scopes = await _scopes(connection, copy_ids)
    plans = {scope: await find_plan(context, scope) for scope in scopes}
    async with unit_of_work.transaction(context) as connection:
        await tables.lock_suppliers(connection, context.tenant_id)
        chosen = await tables.copies_with(connection, copy_ids)
        if len(chosen) != len(set(copy_ids)):
            raise SupplierCopyNotFound("one of these copies does not exist")
        now = await tables.shares_of(connection, [copy.share_id for copy in chosen.values()])
        for copy in chosen.values():
            if copy.status is not CopyStatus.READY:
                raise SupplierCopyWrongState(f"a copy is {copy.status.value}: only one that is ready is sent")
            share = now.get(copy.share_id)
            plan = None if share is None else plans.get(share.scope)
            if share is None or plan is None or share.revision != copy.share_revision:
                raise SupplierCopyOutdated("a share changed since its copy was prepared: prepare it again")
            if (plan.version_id, plan.edits_seq) != (copy.plan_version_id, copy.edits_seq):
                raise SupplierCopyOutdated("another plan was published since a copy was prepared: prepare it again")
        await tables.open_copies(connection, list(chosen.values()), actor.id)
        for copy in chosen.values():
            details = {"plan_version_id": str(copy.plan_version_id), "lines": copy.lines}
            await _record_copy(connection, context, "supplier_copy.sent", copy.id, copy.supplier_id, actor, details)
        sent = await tables.copies_with(connection, copy_ids)
    return [sent[copy_id] for copy_id in dict.fromkeys(copy_ids)]


async def withdraw(unit_of_work: UnitOfWork, context: TenantContext, copy_id: UUID, *, actor: Actor) -> Copy:
    """Nobody reads it from now on. Raises SupplierCopyNotFound or SupplierCopyWrongState."""
    async with unit_of_work.transaction(context) as connection:
        await tables.lock_suppliers(connection, context.tenant_id)
        copy = await _copy(connection, copy_id)
        if copy.closed_at is not None:
            raise SupplierCopyWrongState(f"the copy is {copy.status.value}")
        await tables.withdraw_copy(connection, copy_id, actor.id)
        await _record_copy(connection, context, "supplier_copy.withdrawn", copy_id, copy.supplier_id, actor)
        return await _copy(connection, copy_id)


async def _scopes(connection: AsyncConnection, copy_ids: Sequence[UUID]) -> set[str]:
    chosen = await tables.copies_with(connection, copy_ids)
    found = await tables.shares_of(connection, [copy.share_id for copy in chosen.values()])
    return {share.scope for share in found.values()}


async def _copy(connection: AsyncConnection, copy_id: UUID) -> Copy:
    found = await tables.get_copy(connection, copy_id)
    if found is None:
        raise SupplierCopyNotFound("no such copy")
    return found


async def _share(connection: AsyncConnection, share_id: UUID) -> Share:
    """One in use."""
    found = await tables.get_share(connection, share_id)
    if found is None or found.ended_at is not None:
        raise SupplierShareNotFound("no share in use has this id")
    return found


async def _room(connection: AsyncConnection, terms: ShareTerms, *, but: UUID | None = None) -> None:
    if await tables.shared_lines(connection, but=but) + terms.lines > MAX_TENANT_LINES:
        raise SupplierLimitReached(f"all shares together have at most {MAX_TENANT_LINES} lines")


async def _record_share(
    connection: AsyncConnection,
    context: TenantContext,
    action: str,
    share_id: UUID,
    supplier_id: UUID,
    terms: ShareTerms,
    actor: Actor,
) -> None:
    details: dict[str, str | int | None] = {
        "supplier_id": str(supplier_id),
        "scope": terms.scope,
        "items": len(terms.items),
        "locations": None if terms.locations is None else len(terms.locations),
        "by_location": str(terms.by_location).lower(),
        "periods": terms.periods,
    }
    await record(connection, context.tenant_id, actor, action, target=(SHARE, share_id), details=details)


async def _record_copy(
    connection: AsyncConnection,
    context: TenantContext,
    action: str,
    copy_id: UUID,
    supplier_id: UUID,
    actor: Actor,
    more: Mapping[str, str | int | None] | None = None,
) -> None:
    details = {"supplier_id": str(supplier_id), **(more or {})}
    await record(connection, context.tenant_id, actor, action, target=(COPY, copy_id), details=details)
