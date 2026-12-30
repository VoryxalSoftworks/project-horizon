"""The tables of the groups that a tenant's directory sends over SCIM (migration 20261229_2200_scim_groups), tenant
tables under forced RLS: `scim_groups`, `scim_group_members` and `scim_group_changes`, what the identity worker still
has to look at, a row for each person.

Every statement here takes any number of members at once. The people of a group are found by their ids and not by a
join: after a first sync the planner knows nothing of the new rows, and would compare each member with each person.

`changed_at` names a state of a person's row of changes: the worker reads the row without a lock, since Keycloak answers
in between, and ends it only if that is still its state."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    Boolean,
    Column,
    CursorResult,
    DateTime,
    MetaData,
    Row,
    Table,
    Text,
    Uuid,
    any_,
    cast,
    delete,
    exists,
    false,
    func,
    insert,
    literal,
    select,
    union,
    update,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import insert as upsert
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql import ColumnElement

from horizon.modules.tenancy.domain.scim_filter import Condition
from horizon.modules.tenancy.domain.scim_groups import ScimGroup
from horizon.modules.tenancy.infrastructure.members_table import members as listed_members
from horizon.modules.tenancy.infrastructure.scim_table import scim_users

metadata = MetaData(schema="tenancy")
scim_groups = Table(
    "scim_groups",
    metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("display_name", Text, nullable=False),
    Column("external_id", Text),
    Column("created_at", DateTime(timezone=True)),
    Column("updated_at", DateTime(timezone=True)),
    Column("deleted_at", DateTime(timezone=True)),
)
scim_group_members = Table(
    "scim_group_members",
    metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("group_id", Uuid, primary_key=True),
    Column("user_id", Uuid, primary_key=True),
)
scim_group_changes = Table(
    "scim_group_changes",
    metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("user_id", Uuid, primary_key=True),
    Column("left_roles", ARRAY(Text), nullable=False),
    Column("joined_roles", ARRAY(Text), nullable=False),
    Column("changed_at", DateTime(timezone=True)),
    Column("taking", ARRAY(Text), nullable=False),
    Column("signing_out", Boolean, nullable=False),
    Column("tried_at", DateTime(timezone=True)),
)
_g, _m, _w = scim_groups.c, scim_group_members.c, scim_group_changes.c
_LIVE = _g.deleted_at.is_(None)
_KEY = func.coalesce(_g.external_id, _g.display_name)  # `ScimGroup.key`
_PERSON = exists().where(scim_users.c.id == _m.user_id, scim_users.c.deleted_at.is_(None))


@dataclass(frozen=True, slots=True)
class GroupChange:
    """What is to be looked at for a person, and what an earlier attempt had begun."""

    user_id: UUID
    left: frozenset[str]
    joined: frozenset[str]
    changed_at: datetime
    taking: frozenset[str]
    signing_out: bool


def _group(row: Row[Any]) -> ScimGroup:
    return ScimGroup(row.id, row.display_name, row.external_id, row.created_at, row.updated_at)


def _in(column: ColumnElement[UUID] | Column[UUID], ids: Collection[UUID]) -> ColumnElement[bool]:
    return column == any_(cast(list(ids), ARRAY(Uuid)))


def _count(done: object) -> int:
    assert isinstance(done, CursorResult)
    return done.rowcount


# ---- groups ----------------------------------------------------------------------------------------------------- #


async def count_groups(connection: AsyncConnection, conditions: Sequence[Condition] = ()) -> int:
    query = select(func.count()).select_from(scim_groups).where(_LIVE, *map(_condition, conditions))
    return int((await connection.execute(query)).scalar_one())


async def read_groups(
    connection: AsyncConnection, conditions: Sequence[Condition], *, skip: int, limit: int
) -> list[ScimGroup]:
    """In the order they were added. There are at most `MAX_GROUPS` to skip."""
    query = select(scim_groups).where(_LIVE, *map(_condition, conditions)).order_by(_g.id).offset(skip).limit(limit)
    return [_group(row) for row in await connection.execute(query)]


def _condition(each: Condition) -> ColumnElement[bool]:
    """Every attribute that can be asked for; `scim_group_requests` refuses the others before."""
    value = str(each.value)
    if each.path == "displayname":
        return func.lower(_g.display_name) == func.lower(value)
    if each.path == "externalid":
        return _g.external_id == value
    try:
        named = UUID(value)
    except ValueError:
        return false()
    if each.path == "id":
        return _g.id == named
    return exists().where(_m.group_id == _g.id, _m.user_id == named, _PERSON)


async def get_group(connection: AsyncConnection, group_id: UUID) -> ScimGroup | None:
    query = select(scim_groups).where(_g.id == group_id, _LIVE)
    row = (await connection.execute(query)).one_or_none()
    return None if row is None else _group(row)


async def add_group(
    connection: AsyncConnection, tenant_id: UUID, group_id: UUID, name: str, external_id: str | None
) -> None:
    """Raises `IntegrityError` when another group is the same one to the directory."""
    await connection.execute(
        insert(scim_groups).values(tenant_id=tenant_id, id=group_id, display_name=name, external_id=external_id)
    )


async def write_group(connection: AsyncConnection, group_id: UUID, name: str, external_id: str | None) -> None:
    """Raises `IntegrityError` as `add_group`."""
    values = {"display_name": name, "external_id": external_id, "updated_at": func.now()}
    await connection.execute(update(scim_groups).where(_g.id == group_id).values(**values))


async def touch_group(connection: AsyncConnection, group_id: UUID) -> None:
    await connection.execute(update(scim_groups).where(_g.id == group_id).values(updated_at=func.now()))


async def forget_group(connection: AsyncConnection, group: ScimGroup, *, keep: bool) -> None:
    """Delete the group with its members. `keep`: a pair names it, so it stays known that SCIM sent it."""
    if not keep:
        await connection.execute(delete(scim_groups).where(_g.id == group.id))
        return
    await connection.execute(delete(scim_group_members).where(_m.group_id == group.id))
    await connection.execute(update(scim_groups).where(_g.id == group.id).values(deleted_at=func.now()))


async def keep_former(connection: AsyncConnection, tenant_id: UUID, row_id: UUID, group: ScimGroup) -> None:
    """Remember what a group was called before it was renamed."""
    names = {"display_name": group.display_name, "external_id": group.external_id}
    await connection.execute(insert(scim_groups).values(tenant_id=tenant_id, id=row_id, **names, deleted_at=func.now()))


async def drop_former(connection: AsyncConnection, *, key: str) -> None:
    """The group is there again, or is remembered anew."""
    await connection.execute(delete(scim_groups).where(_g.deleted_at.is_not(None), _KEY == key))


async def ids_of_groups(connection: AsyncConnection, ids: Collection[UUID]) -> set[UUID]:
    return set((await connection.execute(select(_g.id).where(_in(_g.id, ids), _LIVE))).scalars())


async def sent_among(connection: AsyncConnection, keys: Collection[str]) -> frozenset[str]:
    """The ones of `keys` that SCIM has sent, also of groups that are gone."""
    query = select(_KEY).where(_KEY.in_(keys)).distinct()
    return frozenset((await connection.execute(query)).scalars())


async def groups_of(connection: AsyncConnection, user_id: UUID, keys: Collection[str]) -> frozenset[str]:
    """The ones of `keys` whose group the person is in now."""
    query = (
        select(_KEY).join(scim_group_members, _m.group_id == _g.id).where(_LIVE, _m.user_id == user_id, _KEY.in_(keys))
    )
    return frozenset((await connection.execute(query)).scalars())


# ---- members ----------------------------------------------------------------------------------------------------- #


async def people_among(connection: AsyncConnection, ids: Collection[UUID]) -> set[UUID]:
    """The ones that are people the tenant's directory provisioned."""
    query = select(scim_users.c.id).where(_in(scim_users.c.id, ids), scim_users.c.deleted_at.is_(None))
    return set((await connection.execute(query)).scalars())


async def members_of(connection: AsyncConnection, groups: Collection[UUID]) -> dict[UUID, list[UUID]]:
    query = select(_m.group_id, _m.user_id).where(_in(_m.group_id, groups)).order_by(_m.group_id, _m.user_id)
    rows = (await connection.execute(query)).all()
    people = await people_among(connection, {row.user_id for row in rows})
    found: dict[UUID, list[UUID]] = {each: [] for each in groups}
    for row in rows:
        if row.user_id in people:
            found[row.group_id].append(row.user_id)
    return found


async def count_members(connection: AsyncConnection, groups: Collection[UUID] | None = None) -> int:
    """Of these groups, or of all the tenant's."""
    query = select(func.count()).select_from(scim_group_members)
    if groups is not None:
        query = query.where(_in(_m.group_id, groups))
    return int((await connection.execute(query)).scalar_one())


async def add_members(connection: AsyncConnection, tenant_id: UUID, group_id: UUID, ids: Collection[UUID]) -> set[UUID]:
    """Who was not a member yet."""
    each = func.unnest(cast(list(ids), ARRAY(Uuid))).column_valued("each")
    query = select(literal(tenant_id, Uuid), literal(group_id, Uuid), each)
    done = await connection.execute(
        upsert(scim_group_members)
        .from_select(["tenant_id", "group_id", "user_id"], query)
        .on_conflict_do_nothing()
        .returning(_m.user_id)
    )
    return set(done.scalars())


async def remove_members(connection: AsyncConnection, group_id: UUID, ids: Collection[UUID]) -> set[UUID]:
    """Who was a member."""
    if not ids:
        return set()
    done = await connection.execute(
        delete(scim_group_members).where(_m.group_id == group_id, _in(_m.user_id, ids)).returning(_m.user_id)
    )
    return set(done.scalars())


async def keep_members(connection: AsyncConnection, group_id: UUID, ids: Collection[UUID]) -> set[UUID]:
    """Remove everybody but these. Who was a member."""
    now = (await connection.execute(select(_m.user_id).where(_m.group_id == group_id))).scalars()
    return await remove_members(connection, group_id, set(now) - set(ids))


async def leave_groups(connection: AsyncConnection, user_id: UUID) -> None:
    """Somebody the directory deleted is in no group, and is shut out: there is nothing else to look at."""
    await connection.execute(delete(scim_group_members).where(_m.user_id == user_id))
    await connection.execute(delete(scim_group_changes).where(_w.user_id == user_id))


# ---- what is to be looked at -------------------------------------------------------------------------------------- #


async def put_changes(
    connection: AsyncConnection,
    tenant_id: UUID,
    people: Collection[UUID],
    *,
    left: Collection[str],
    joined: Collection[str],
) -> None:
    """These people may have left, or joined, the groups of these roles. What was to be looked at already stays."""
    each = func.unnest(cast(list(people), ARRAY(Uuid))).column_valued("each")
    query = select(
        literal(tenant_id, Uuid),
        each,
        cast(sorted(left), ARRAY(Text)),
        cast(sorted(joined), ARRAY(Text)),
        func.clock_timestamp(),
    ).order_by(each)  # in one order, so that two requests never wait for each other
    names = ["tenant_id", "user_id", "left_roles", "joined_roles", "changed_at"]
    statement = upsert(scim_group_changes).from_select(names, query)
    new = statement.excluded

    def both(column: str) -> ColumnElement[Any]:
        role = func.unnest(_w[column].op("||")(new[column])).column_valued("role")
        return func.array(select(role).distinct().scalar_subquery())

    await connection.execute(
        statement.on_conflict_do_update(
            index_elements=["tenant_id", "user_id"],
            set_={
                "left_roles": both("left_roles"),
                "joined_roles": both("joined_roles"),
                "changed_at": func.clock_timestamp(),
            },
        )
    )


async def anything_to_change(connection: AsyncConnection) -> bool:
    return bool((await connection.execute(select(exists().select_from(scim_group_changes)))).scalar_one())


async def next_changes(connection: AsyncConnection, limit: int) -> list[GroupChange]:
    """Those never tried first, so that somebody who always fails holds up nobody."""
    order = (_w.tried_at.asc().nulls_first(), _w.changed_at)
    return [_change(row) for row in await connection.execute(select(scim_group_changes).order_by(*order).limit(limit))]


async def get_change(connection: AsyncConnection, user_id: UUID) -> GroupChange | None:
    row = (await connection.execute(select(scim_group_changes).where(_w.user_id == user_id))).one_or_none()
    return None if row is None else _change(row)


def _change(row: Row[Any]) -> GroupChange:
    return GroupChange(
        row.user_id,
        frozenset(row.left_roles),
        frozenset(row.joined_roles),
        row.changed_at,
        frozenset(row.taking),
        row.signing_out,
    )


async def begin_change(connection: AsyncConnection, change: GroupChange, taking: Collection[str]) -> bool:
    """Write that these roles are being taken and the sessions ended. False when the row changed since it was read."""
    same = (_w.user_id == change.user_id, _w.changed_at == change.changed_at)
    values = {"taking": sorted(taking), "signing_out": True}
    return _count(await connection.execute(update(scim_group_changes).where(*same).values(**values))) == 1


async def is_begun(connection: AsyncConnection, user_id: UUID) -> bool:
    """Whether what was begun is still to be made."""
    query = select(exists().where(_w.user_id == user_id, _w.signing_out))
    return bool((await connection.execute(query)).scalar_one())


async def tried_change(connection: AsyncConnection, change: GroupChange) -> None:
    await connection.execute(update(scim_group_changes).where(_w.user_id == change.user_id).values(tried_at=func.now()))


async def end_change(connection: AsyncConnection, change: GroupChange) -> None:
    """It is made. What was added since it was read stays to be looked at."""
    mine = _w.user_id == change.user_id
    done = await connection.execute(delete(scim_group_changes).where(mine, _w.changed_at == change.changed_at))
    if _count(done) == 0:
        await connection.execute(
            update(scim_group_changes).where(mine).values(taking=cast([], ARRAY(Text)), signing_out=False)
        )


async def write_roles(connection: AsyncConnection, account_id: str, roles: Collection[str]) -> None:
    """The member's roles in the tenant's list, and nothing else of them."""
    await connection.execute(
        update(listed_members)
        .where(listed_members.c.user_id == account_id)
        .values(roles=sorted(roles), updated_at=func.now())
    )


async def tidy(connection: AsyncConnection, named: Collection[str]) -> None:
    """Delete what nothing needs any more: groups that are gone and that no pair names, and what is left of people whom
    the directory deleted while they were being added to a group."""
    await connection.execute(delete(scim_groups).where(_g.deleted_at.is_not(None), _KEY.not_in(named)))
    here = union(select(_m.user_id), select(_w.user_id))
    ids = set((await connection.execute(here)).scalars())
    gone = ids - await people_among(connection, ids)
    if gone:
        await connection.execute(delete(scim_group_members).where(_in(_m.user_id, gone)))
        await connection.execute(delete(scim_group_changes).where(_in(_w.user_id, gone)))
