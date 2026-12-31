"""What a tenant's directory asks for about its groups over SCIM: the API's side (issue #591, ADR-0035).

As for people (`scim_requests`), the API never asks Keycloak. It writes the groups and who is in them. When a pair of
group and role of the SSO connection names the group, it also writes for each person which roles they may have left or
joined, and makes the tenant's `scim-apply` row of `core.due_work` due, in the same transaction. The identity worker
decides what that means (`scim_group_access`). Any other group makes no work.

Requests that change groups run one after the other in a tenant, so that the limits hold and no two wait for each
other's rows. None of them waits for the worker, which holds no row of theirs while Keycloak answers."""

from __future__ import annotations

import unicodedata
from collections.abc import Collection, Sequence
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.ids import uuid7
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.tenancy.application.scim_requests import wake, writing
from horizon.modules.tenancy.domain.errors import ScimGroupExists, ScimGroupNotFound, ScimInvalid
from horizon.modules.tenancy.domain.scim_filter import Condition
from horizon.modules.tenancy.domain.scim_groups import (
    MAX_GROUPS,
    MAX_MEMBERS,
    MAX_MEMBERSHIPS,
    Edit,
    Mapped,
    ScimGroup,
    with_members,
)
from horizon.modules.tenancy.infrastructure import scim_groups_table as table
from horizon.modules.tenancy.infrastructure import sso_table
from horizon.modules.tenancy.infrastructure.scim_table import lock_creation

TARGET = "scim_group"  # the audit target's type
_TEXTS = frozenset({"id", "displayname", "externalid", "members", "members.value"})
_SAME = "another group has this `externalId`, or this name and no `externalId`"


async def mapped_groups(connection: AsyncConnection, *, sent: bool = False) -> list[Mapped]:
    """The tenant's pairs of group and role, and which of their groups SCIM `sent`, when that is asked for. Several
    while a change of the pairs is not made (`sso_table.pairs_known`)."""
    found = []
    for pairs in await sso_table.pairs_known(connection):
        keys = {pair.group for pair in pairs}
        by_role = {pair.role: frozenset(each.group for each in pairs if each.role == pair.role) for pair in pairs}
        found.append(Mapped(by_role, await table.sent_among(connection, keys) if sent and keys else frozenset()))
    return found


async def _roles_of(connection: AsyncConnection, key: str) -> frozenset[str]:
    """The roles that a pair gives the group."""
    return frozenset().union(*(each.roles_of(key) for each in await mapped_groups(connection)))


async def create_group(unit_of_work: UnitOfWork, context: TenantContext, edit: Edit, *, actor: Actor) -> ScimGroup:
    """Raises `ScimInvalid`, or `ScimGroupExists` for a group that the directory sent before."""
    group_id, name, external_id = uuid7(), edit.names["displayname"], edit.names.get("externalid")
    assert name is not None  # `scim_groups.created` refuses it
    async with writing(unit_of_work, context, exists=ScimGroupExists(_SAME)) as connection:
        await lock_creation(connection, context.tenant_id)
        if await table.count_groups(connection) >= MAX_GROUPS:
            raise ScimInvalid(f"at most {MAX_GROUPS} groups are kept", "tooMany")
        people = await _people(connection, edit)
        await table.add_group(connection, context.tenant_id, group_id, name, external_id)
        group = await _existing(connection, group_id)
        await table.drop_former(connection, key=group.key)
        joined = await _add(connection, context, group_id, people)
        await _changed(connection, context, joined, joined=await _roles_of(connection, group.key))
        counts = {"members_added": len(joined), "groups_not_followed": edit.nested}
        await _recorded(connection, context, actor, "scim.group_created", group_id, **counts)
        return with_members(group, sorted(joined))


async def change_group(
    unit_of_work: UnitOfWork, context: TenantContext, group_id: UUID, edit: Edit, *, actor: Actor, read: bool = False
) -> ScimGroup:
    """Make what `edit` says. One that changes nothing writes nothing. The answer has the members when they are to be
    `read`. Raises `ScimGroupNotFound`, `ScimInvalid` or `ScimGroupExists`."""
    async with writing(unit_of_work, context, exists=ScimGroupExists(_SAME)) as connection:
        await lock_creation(connection, context.tenant_id)
        group = await _existing(connection, group_id)
        people = await _people(connection, edit)
        left = set[UUID]()
        if edit.replaces:
            left = await table.keep_members(connection, group_id, people)
        elif edit.removed:
            left = await table.remove_members(connection, group_id, edit.removed)
        joined = await _add(connection, context, group_id, people)
        names = await _rename(connection, context, group, edit)
        if (left or joined) and not names:
            await table.touch_group(connection, group_id)
        now = await _existing(connection, group_id)
        before, after = await _roles_of(connection, group.key), await _roles_of(connection, now.key)
        await _changed(connection, context, left, left=before)
        await _changed(connection, context, joined, joined=after)
        if group.key != now.key and before | after:  # to everybody else: the old group is left, the new one joined
            stayed = set((await table.members_of(connection, [group_id]))[group_id]) - joined
            await _changed(connection, context, stayed, left=before, joined=after)
        if names or left or joined:
            await _recorded(
                connection,
                context,
                actor,
                "scim.group_changed",
                group_id,
                attributes=",".join(names),
                members_added=len(joined),
                members_removed=len(left),
                groups_not_followed=edit.nested,
            )
        return await _with_members(connection, now, read=read)


async def delete_group(unit_of_work: UnitOfWork, context: TenantContext, group_id: UUID, *, actor: Actor) -> None:
    """Everybody has left the group. Raises `ScimGroupNotFound`, also for one deleted before."""
    async with writing(unit_of_work, context) as connection:
        await lock_creation(connection, context.tenant_id)
        group = await _existing(connection, group_id)
        roles = await _roles_of(connection, group.key)
        members = (await table.members_of(connection, [group_id]))[group_id] if roles else []
        if roles:
            await table.drop_former(connection, key=group.key)
        await table.forget_group(connection, group, keep=bool(roles))
        await _changed(connection, context, members, left=roles)
        await _recorded(connection, context, actor, "scim.group_deleted", group_id)


async def read_group(
    unit_of_work: UnitOfWork, context: TenantContext, group_id: UUID, *, members: bool = True
) -> ScimGroup:
    async with unit_of_work.transaction(context) as connection:
        return await _with_members(connection, await _existing(connection, group_id), read=members)


async def find_groups(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    conditions: Sequence[Condition],
    *,
    skip: int,
    limit: int,
    members: bool = False,
) -> tuple[list[ScimGroup], int]:
    """A page of the groups for which every condition holds, and how many they are. Raises `ScimInvalid`."""
    for each in conditions:
        _check_condition(each)
    async with unit_of_work.transaction(context) as connection:
        total = await table.count_groups(connection, conditions)
        if limit == 0 or skip >= total:
            return [], total
        found = await table.read_groups(connection, conditions, skip=skip, limit=limit)
        if not members:
            return found, total
        ids = [each.id for each in found]
        if await table.count_members(connection, ids) > MAX_MEMBERS:
            raise ScimInvalid(f"these groups have more than {MAX_MEMBERS} members: ask for fewer at a time", "tooMany")
        people = await table.members_of(connection, ids)
        return [with_members(each, people[each.id]) for each in found], total


async def _with_members(connection: AsyncConnection, group: ScimGroup, *, read: bool) -> ScimGroup:
    if not read:
        return group
    return with_members(group, (await table.members_of(connection, [group.id]))[group.id])


async def _people(connection: AsyncConnection, edit: Edit) -> list[UUID]:
    """The people to add. A group among them is counted and left out. Raises `ScimInvalid` for anybody else: left out
    in silence, the directory would think that they are in, and their leaving would never be seen."""
    asked = list(edit.added)
    if len(asked) > MAX_MEMBERS:
        raise ScimInvalid(f"a group has at most {MAX_MEMBERS} members", "tooMany")
    if not asked:
        return []
    known = await table.people_among(connection, asked)
    if len(known) < len(asked):
        groups = await table.ids_of_groups(connection, [each for each in asked if each not in known])
        for position, each in enumerate(asked, start=1):
            if each not in known and each not in groups:
                raise ScimInvalid(f"of the members to add, number {position} is not a user provisioned here")
        edit.nested += len(groups)
    return [each for each in asked if each in known]


async def _add(
    connection: AsyncConnection, context: TenantContext, group_id: UUID, people: Collection[UUID]
) -> set[UUID]:
    if not people:
        return set()
    added = await table.add_members(connection, context.tenant_id, group_id, people)
    if added:
        if await table.count_members(connection, [group_id]) > MAX_MEMBERS:
            raise ScimInvalid(f"a group has at most {MAX_MEMBERS} members", "tooMany")
        if await table.count_members(connection) > MAX_MEMBERSHIPS:
            raise ScimInvalid(f"the groups have at most {MAX_MEMBERSHIPS} members in all", "tooMany")
    return added


async def _rename(connection: AsyncConnection, context: TenantContext, group: ScimGroup, edit: Edit) -> list[str]:
    """Write the names that differ. Which attributes they are. An old name that a pair has stays known."""
    name = edit.names.get("displayname") or group.display_name
    external_id = edit.names.get("externalid", group.external_id)
    pairs = (("displayName", name, group.display_name), ("externalId", external_id, group.external_id))
    names = [attribute for attribute, new, old in pairs if new != old]
    if names:
        await table.write_group(connection, group.id, name, external_id)
        key = external_id or name
        if key != group.key:
            await table.drop_former(connection, key=key)
            if await _roles_of(connection, group.key):
                await table.drop_former(connection, key=group.key)
                await table.keep_former(connection, context.tenant_id, uuid7(), group)
    return names


async def _changed(
    connection: AsyncConnection,
    context: TenantContext,
    people: Collection[UUID],
    *,
    left: Collection[str] = (),
    joined: Collection[str] = (),
) -> None:
    if people and (left or joined):
        await table.put_changes(connection, context.tenant_id, people, left=left, joined=joined)


def _check_condition(each: Condition) -> None:
    if each.path not in _TEXTS or each.inside:
        raise ScimInvalid("groups are found by `id`, `displayName`, `externalId` and `members`", "invalidFilter")
    if not isinstance(each.value, str) or any(unicodedata.category(mark) in ("Cc", "Cs") for mark in each.value):
        raise ScimInvalid("the value is not a text", "invalidFilter")


async def _existing(connection: AsyncConnection, group_id: UUID) -> ScimGroup:
    group = await table.get_group(connection, group_id)
    if group is None:
        raise ScimGroupNotFound("no such group")
    return group


async def _recorded(
    connection: AsyncConnection, context: TenantContext, actor: Actor, action: str, group_id: UUID, **details: str | int
) -> None:
    """The event of a request, which made its changes: the worker is started if they left it something."""
    await record(connection, context.tenant_id, actor, action, target=(TARGET, group_id), details=details)
    if await table.anything_to_change(connection):
        await wake(connection, context)
