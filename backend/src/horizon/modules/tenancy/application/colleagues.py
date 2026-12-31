"""The members of a tenant as other members see them: who they are where something of theirs is shown, and whom a
comment may mention (issue #108)."""

from __future__ import annotations

from collections.abc import Collection

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.permissions import ROLES, Permission, permissions_for
from horizon.modules.tenancy.domain.members import Member, MemberState
from horizon.modules.tenancy.infrastructure import members_table

MIN_SEARCH = 2  # characters of an address


def can(member: Member, permission: Permission) -> bool:
    """Whether the member can use the permission today. Data scopes, once there are any (08 §3), narrow it here."""
    return _holds(member.state, member.roles, permission)


def _holds(state: MemberState, roles: Collection[str], permission: Permission) -> bool:
    return state is MemberState.ACTIVE and permission in permissions_for(roles)


async def who_can(connection: AsyncConnection, user_ids: Collection[str], permission: Permission) -> frozenset[str]:
    """Those of these users who are members that can use the permission today, for the worker."""
    found = await members_table.standing_of_users(connection, user_ids)
    return frozenset(user_id for user_id, state, roles in found if _holds(state, roles, permission))


async def members_who_can(connection: AsyncConnection, permission: Permission, *, limit: int) -> list[str]:
    """The users who can use the permission today, at most `limit`, for the worker that tells them something."""
    roles = [role for role in ROLES if permission in permissions_for([role])]
    return await members_table.users_with_roles(connection, roles, limit)


async def active_tenant_admins(connection: AsyncConnection) -> list[str]:
    """The users who are tenant admins today, for the worker that tells them something."""
    return await members_table.users_of_admins(connection)


async def read_colleagues(connection: AsyncConnection, user_ids: Collection[str]) -> dict[str, Member]:
    """The members of the tenant that `connection` is bound to, by user id. Whoever is not one, or is no more, is not
    in it."""
    return {one.user_id: one for one in await members_table.members_of_users(connection, user_ids)}


async def find_colleagues(
    connection: AsyncConnection, start: str, permission: Permission, *, limit: int
) -> list[Member]:
    """The first members, by address, who have the permission and whose address starts like this. Fewer than
    `MIN_SEARCH` characters, spaces around them aside, find nobody."""
    start = start.strip().lower()
    if len(start) < MIN_SEARCH:
        return []
    roles = [role for role in ROLES if permission in permissions_for([role])]
    found = await members_table.members_by_address(connection, start, roles, limit)
    return [one for one in found if can(one, permission)]
