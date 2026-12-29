"""What part of the planning data a member may see and edit (issue #562, 08-multi-tenancy-and-security §3). A tenant
admin sets and removes it; it counts from the member's next request.

It is recorded in the audit log in the transaction of the change, with the ids of the rows before and after and counts:
the codes stay in the table."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.data_scope import DataScope, Limit
from horizon.core.http.preconditions import Precondition
from horizon.core.ids import uuid7
from horizon.core.permissions import TENANT_ADMIN
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.tenancy.domain.errors import MemberIsAdmin, MemberNotFound, OwnMembership
from horizon.modules.tenancy.domain.members import Member
from horizon.modules.tenancy.infrastructure import data_scopes_table, members_table


def tag_of(scope: DataScope | None) -> str:
    """The version of a member's scope, for its ETag."""
    return "none" if scope is None else str(scope.id)


async def data_scope_of(unit_of_work: UnitOfWork, context: TenantContext, user_id: str) -> DataScope | None:
    """The scope of a user of the tenant now; None: they see all of it."""
    async with unit_of_work.transaction(context) as connection:
        return await data_scopes_table.read_scope(connection, user_id)


async def get_data_scope(unit_of_work: UnitOfWork, context: TenantContext, member_id: UUID) -> DataScope | None:
    """Raises MemberNotFound."""
    async with unit_of_work.transaction(context) as connection:
        member = await _member(connection, member_id)
        return await data_scopes_table.read_scope(connection, member.user_id)


async def set_data_scope(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    member_id: UUID,
    limits: tuple[Limit, ...],
    *,
    expected: Precondition,
    actor: Actor,
) -> DataScope:
    """Limit a member, also one still invited, to `limits`. Raises InvalidDataScope, MemberNotFound, OwnMembership,
    MemberIsAdmin for a tenant admin, also one about to be, who could lift it, or PreconditionFailed."""
    wanted = DataScope(uuid7(), limits)
    async with unit_of_work.transaction(context) as connection:
        member, before = await _to_change(connection, context, member_id, expected, actor)
        # A role is granted later, by the worker. Who asks for it holds the same lock, so one of the two sees the other.
        if TENANT_ADMIN in member.roles or await members_table.becomes_admin(connection, member_id):
            raise MemberIsAdmin("a tenant admin sees the whole tenant: change their roles first")
        if before is not None and before.limits == limits:
            return before
        await data_scopes_table.add_scope(connection, context.tenant_id, wanted.id, member.user_id, limits, actor.id)
        await record(
            connection,
            context.tenant_id,
            actor,
            "member.data_scope_changed",
            target=("member", member.id),
            details={
                "scope_before": None if before is None else str(before.id),
                "scope_after": str(wanted.id),
                "hierarchies": len(limits),
                "codes": sum(len(one.codes) for one in limits),
            },
        )
    return wanted


async def remove_data_scope(
    unit_of_work: UnitOfWork, context: TenantContext, member_id: UUID, *, expected: Precondition, actor: Actor
) -> None:
    """Let a member see the whole tenant again. Raises MemberNotFound, OwnMembership or PreconditionFailed."""
    async with unit_of_work.transaction(context) as connection:
        member, before = await _to_change(connection, context, member_id, expected, actor)
        if before is None:
            return
        id_ = uuid7()
        await data_scopes_table.add_scope(connection, context.tenant_id, id_, member.user_id, (), actor.id)
        await record(
            connection,
            context.tenant_id,
            actor,
            "member.data_scope_removed",
            target=("member", member.id),
            details={"scope_before": str(before.id), "scope_after": str(id_)},
        )


async def _member(connection: AsyncConnection, member_id: UUID) -> Member:
    member = await members_table.get_member(connection, member_id)
    if member is None:
        raise MemberNotFound("no such member")
    return member


async def _to_change(
    connection: AsyncConnection, context: TenantContext, member_id: UUID, expected: Precondition, actor: Actor
) -> tuple[Member, DataScope | None]:
    member = await _member(connection, member_id)
    if member.user_id == actor.id:
        raise OwnMembership("nobody changes their own data scope")
    await data_scopes_table.lock_scope(connection, context.tenant_id, member.user_id)
    before = await data_scopes_table.read_scope(connection, member.user_id)
    expected.check(tag_of(before))
    return member, before
