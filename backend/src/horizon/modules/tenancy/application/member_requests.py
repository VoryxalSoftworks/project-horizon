"""What a tenant admin asks of the tenant's members, and what an invitee accepts: the API's side (issue #77, ADR-0023).

The API holds no credential of the identity provider. Each request checks what the tenant's own tables can tell, records
the change with who asked for it, and starts a workflow that the identity worker runs (`member_changes`). That worker
checks again with the identity provider, which has the last word.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection
from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.pagination import PageParams
from horizon.core.http.preconditions import Precondition
from horizon.core.ids import uuid7
from horizon.core.permissions import TENANT_ADMIN
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.tenancy.domain.errors import (
    InvitationNotFound,
    MemberChangeNotFound,
    MemberExists,
    MemberHasDataScope,
    MemberNotFound,
    OwnMembership,
)
from horizon.modules.tenancy.domain.members import ChangeKind, Member, MemberChange, MemberState
from horizon.modules.tenancy.infrastructure import data_scopes_table, members_table, sso_table

StartChange = Callable[[TenantContext, UUID], Awaitable[None]]  # starts the workflow of a recorded change


async def request_invitation_in(
    connection: AsyncConnection,
    context: TenantContext,
    *,
    email: str,
    roles: frozenset[str],
    locale: str,
    actor: Actor,
) -> MemberChange:
    """Ask for an invitation, in the caller's transaction; start the change once it commits. An address invited before
    is invited again. `email` is in its normal form. Raises `MemberExists` for a member who has accepted, and
    `MemberHasDataScope` for a limited one who would be a tenant admin."""
    member = await members_table.member_of_email(connection, email)
    if member is not None and member.state is not MemberState.INVITED:
        raise MemberExists("this address is already a member's: change their roles instead")
    if member is not None:
        await _may_hold(connection, context, member, roles)
    change = _change(ChangeKind.INVITE, uuid7() if member is None else member.id, actor)
    change = replace(change, email=email, locale=locale, roles=roles)
    await _ask(connection, context, change, "invitation.requested", actor)
    return change


async def _may_hold(connection: AsyncConnection, context: TenantContext, member: Member, roles: frozenset[str]) -> None:
    """Refuse the role of a tenant admin to a member with a data scope. The lock is that of a change of the scope, so
    neither can miss the other."""
    if TENANT_ADMIN not in roles:
        return
    await data_scopes_table.lock_scope(connection, context.tenant_id, member.user_id)
    if await data_scopes_table.read_scope(connection, member.user_id) is not None:
        raise MemberHasDataScope("a tenant admin sees the whole tenant: remove the data scope first")


async def accept_invitation(
    unit_of_work: UnitOfWork, start: StartChange, context: TenantContext, *, actor: Actor
) -> MemberChange:
    """Accept the invitation of the signed-in user, `actor`, to the tenant of their token. Raises
    `InvitationNotFound`, also for one that has expired."""
    async with unit_of_work.transaction(context) as connection:
        member = await members_table.member_of_user(connection, actor.id)
        if member is None or not open_invitation(member, datetime.now(UTC)):
            raise InvitationNotFound("you have no invitation here that can be accepted")
        change = _change(ChangeKind.ACCEPT, member.id, actor)
        await _ask(connection, context, change, "invitation.accepted", actor)
    await start(context, change.id)
    return change


async def request_roles(
    unit_of_work: UnitOfWork,
    start: StartChange,
    context: TenantContext,
    member_id: UUID,
    roles: frozenset[str],
    *,
    expected: Precondition,
    actor: Actor,
) -> MemberChange:
    """Ask for a member to have exactly `roles`. Raises `MemberNotFound`, `OwnMembership`,
    `PreconditionFailed`, or `MemberHasDataScope` for a limited member who would be a tenant admin."""
    async with unit_of_work.transaction(context) as connection:
        member = await _another(connection, member_id, actor)
        expected.check(member.tag)
        await _may_hold(connection, context, member, roles)
        change = replace(_change(ChangeKind.ROLES, member.id, actor), roles=roles, roles_before=member.roles)
        await _ask(connection, context, change, "member.roles_requested", actor)
    await start(context, change.id)
    return change


async def request_removal(
    unit_of_work: UnitOfWork, start: StartChange, context: TenantContext, member_id: UUID, *, actor: Actor
) -> MemberChange:
    """Ask for a member, or an invited one, to be removed. Raises `MemberNotFound` or `OwnMembership`."""
    async with unit_of_work.transaction(context) as connection:
        member = await _another(connection, member_id, actor)
        change = _change(ChangeKind.REMOVE, member.id, actor)
        await _ask(connection, context, change, "member.removal_requested", actor)
    await start(context, change.id)
    return change


async def list_members(
    unit_of_work: UnitOfWork, context: TenantContext, page: PageParams
) -> tuple[list[Member], str | None]:
    async with unit_of_work.transaction(context) as connection:
        return await members_table.read_member_page(connection, page)


async def get_member(unit_of_work: UnitOfWork, context: TenantContext, member_id: UUID) -> Member:
    async with unit_of_work.transaction(context) as connection:
        return await _existing(connection, member_id)


async def groups_decide(unit_of_work: UnitOfWork, context: TenantContext, members: Collection[Member]) -> bool:
    """Whether the roles of those of these members who came through the tenant's provider are its groups'."""
    if not any(each.federated for each in members):
        return False
    async with unit_of_work.transaction(context) as connection:
        return await sso_table.groups_decide(connection)


async def get_member_change(unit_of_work: UnitOfWork, context: TenantContext, change_id: UUID) -> MemberChange:
    async with unit_of_work.transaction(context) as connection:
        change = await members_table.get_change(connection, change_id)
    if change is None:
        raise MemberChangeNotFound("no such change")
    return change


def open_invitation(member: Member, now: datetime) -> bool:
    """Whether the member has an invitation that can be accepted at `now`."""
    return member.state is MemberState.INVITED and member.expires_at is not None and now < member.expires_at


def _change(kind: ChangeKind, member_id: UUID, actor: Actor) -> MemberChange:
    return MemberChange(uuid7(), member_id, kind, requested_by=actor.id, created_at=datetime.now(UTC))


async def _ask(
    connection: AsyncConnection, context: TenantContext, change: MemberChange, action: str, actor: Actor
) -> None:
    """Record the change and who asked for it. The worker's own event names the same change."""
    await members_table.insert_change(connection, context.tenant_id, change)
    details: dict[str, str | int | None] = {"change_id": str(change.id)}
    if change.roles:
        details["roles"] = ",".join(sorted(change.roles))
    await record(connection, context.tenant_id, actor, action, target=("member", change.member_id), details=details)


async def _existing(connection: AsyncConnection, member_id: UUID) -> Member:
    member = await members_table.get_member(connection, member_id)
    if member is None:
        raise MemberNotFound("no such member")
    return member


async def _another(connection: AsyncConnection, member_id: UUID, actor: Actor) -> Member:
    member = await _existing(connection, member_id)
    if member.user_id == actor.id:
        raise OwnMembership("nobody changes or removes their own membership")
    return member
