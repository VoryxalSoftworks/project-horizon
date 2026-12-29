"""The tables tenancy.members and tenancy.member_changes (migration 20261223_0200_members), tenant tables under forced
RLS: a transaction sees only the rows of the tenant it is bound to. The API reads both and inserts changes; the
identity worker and the operator's member commands (`identity_rt`) write the rest."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    MetaData,
    Row,
    Table,
    Text,
    Uuid,
    case,
    delete,
    func,
    null,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql import ColumnElement

from horizon.core.http.pagination import PageParams, paginate, query_digest
from horizon.core.permissions import TENANT_ADMIN
from horizon.modules.tenancy.domain.members import (
    CHANGE_BUDGET,
    CHANGE_LOST,
    ChangeKind,
    ChangeStatus,
    Member,
    MemberChange,
    MemberState,
)

metadata = MetaData(schema="tenancy")
members = Table(
    "members",
    metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("user_id", Text, nullable=False),
    Column("email", Text),
    Column("locale", Text),
    Column("roles", ARRAY(Text), nullable=False),
    Column("state", Text, nullable=False),
    Column("expires_at", DateTime(timezone=True)),
    Column("updated_at", DateTime(timezone=True)),
    Column("federated", Boolean, nullable=False),
)
member_changes = Table(
    "member_changes",
    metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("member_id", Uuid, nullable=False),
    Column("kind", Text, nullable=False),
    Column("email", Text),
    Column("locale", Text),
    Column("roles", ARRAY(Text)),
    Column("roles_before", ARRAY(Text)),
    Column("requested_by", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("error_code", Text),
    Column("created_at", DateTime(timezone=True)),
    Column("invited_at", DateTime(timezone=True)),
    Column("finished_at", DateTime(timezone=True)),
)


def _member(row: Row[Any]) -> Member:
    return Member(
        row.id,
        row.user_id,
        row.email,
        row.locale,
        frozenset(row.roles),
        MemberState(row.state),
        row.expires_at,
        federated=row.federated,
    )


async def _one(connection: AsyncConnection, condition: ColumnElement[bool]) -> Member | None:
    row = (await connection.execute(select(members).where(condition))).one_or_none()
    return None if row is None else _member(row)


async def get_member(connection: AsyncConnection, member_id: UUID) -> Member | None:
    return await _one(connection, members.c.id == member_id)


async def member_of_user(connection: AsyncConnection, user_id: str) -> Member | None:
    return await _one(connection, members.c.user_id == user_id)


async def contact_of_user(connection: AsyncConnection, user_id: str) -> tuple[str | None, str | None] | None:
    """The address and the invitation's language of a member who is not disabled. It reads no other column: the worker
    may not."""
    query = select(members.c.email, members.c.locale).where(
        members.c.user_id == user_id, members.c.state != MemberState.DISABLED.value
    )
    row = (await connection.execute(query)).first()
    return None if row is None else (row.email, row.locale)


async def member_of_email(connection: AsyncConnection, email: str) -> Member | None:
    return await _one(connection, members.c.email == email)


async def members_of_users(connection: AsyncConnection, user_ids: Collection[str]) -> list[Member]:
    if not user_ids:
        return []
    query = select(members).where(members.c.user_id.in_(user_ids))
    return [_member(row) for row in await connection.execute(query)]


async def standing_of_users(
    connection: AsyncConnection, user_ids: Collection[str]
) -> list[tuple[str, MemberState, frozenset[str]]]:
    """The state and the roles of those of these users who are members. It reads no other column: the worker may
    not."""
    if not user_ids:
        return []
    query = select(members.c.user_id, members.c.state, members.c.roles).where(members.c.user_id.in_(user_ids))
    return [(row.user_id, MemberState(row.state), frozenset(row.roles)) for row in await connection.execute(query)]


async def members_by_address(
    connection: AsyncConnection, start: str, roles: Collection[str], most: int
) -> list[Member]:
    """Active members with one of these roles whose address starts like this, in the order of their addresses; at most
    `most`."""
    query = select(members).where(
        members.c.state == MemberState.ACTIVE.value,
        func.lower(members.c.email).startswith(start, autoescape=True),
        members.c.roles.overlap(sorted(roles)),
    )
    return [_member(row) for row in await connection.execute(query.order_by(members.c.email).limit(most))]


async def read_member_page(connection: AsyncConnection, page: PageParams) -> tuple[list[Member], str | None]:
    """The tenant's members, in the order they were invited."""
    rows, cursor = await paginate(
        connection, select(members), [members.c.id], page, query_id=query_digest("tenancy.members")
    )
    return [_member(row) for row in rows], cursor


async def write_invited(connection: AsyncConnection, tenant_id: UUID, member: Member) -> UUID | None:
    """Add or renew an invited member; the id of the row. A row of the same address keeps its id. None, and nothing
    written, when that row is no longer an invited member's."""
    values = {
        "user_id": member.user_id,
        "locale": member.locale,
        "roles": sorted(member.roles),
        "state": MemberState.INVITED.value,
        "expires_at": member.expires_at,
    }
    statement = (
        insert(members)
        .values(tenant_id=tenant_id, id=member.id, email=member.email, **values)
        .on_conflict_do_update(
            index_elements=["tenant_id", "email"],
            set_={**values, "updated_at": func.now()},
            where=members.c.state == MemberState.INVITED.value,
        )
        .returning(members.c.id)
    )
    row_id: UUID | None = (await connection.execute(statement)).scalar_one_or_none()
    return row_id


async def write_invited_roles(connection: AsyncConnection, member_id: UUID, roles: frozenset[str]) -> None:
    """The roles that accepting will grant."""
    await connection.execute(
        update(members)
        .where(members.c.id == member_id, members.c.state == MemberState.INVITED.value)
        .values(roles=sorted(roles), updated_at=func.now())
    )


async def write_granted_roles(connection: AsyncConnection, user_id: str, roles: frozenset[str]) -> None:
    """The roles the user holds now, if the table has them: with roles, an invited member is an active one."""
    invited = members.c.state == MemberState.INVITED.value
    await connection.execute(
        update(members)
        .where(members.c.user_id == user_id)
        .values(
            roles=sorted(roles),
            state=case((invited, MemberState.ACTIVE.value), else_=members.c.state),
            expires_at=null(),
            updated_at=func.now(),
        )
    )


async def disable_member(connection: AsyncConnection, user_id: str) -> None:
    await connection.execute(
        update(members)
        .where(members.c.user_id == user_id)
        .values(state=MemberState.DISABLED.value, expires_at=null(), updated_at=func.now())
    )


async def delete_member(connection: AsyncConnection, user_id: str) -> None:
    """Forget the member: the audit log keeps that they were one."""
    await connection.execute(delete(members).where(members.c.user_id == user_id))


async def active_admins(connection: AsyncConnection) -> list[str]:
    """The users the table lists as the tenant's active admins, those listed first ahead."""
    found = select(members.c.user_id).where(
        members.c.state == MemberState.ACTIVE.value, members.c.roles.contains([TENANT_ADMIN])
    )
    return list((await connection.execute(found.order_by(members.c.id))).scalars())


async def users_of_admins(connection: AsyncConnection) -> list[str]:
    """The users of `active_admins`, for the worker, which may not read a member's id."""
    found = select(members.c.user_id).where(
        members.c.state == MemberState.ACTIVE.value, members.c.roles.contains([TENANT_ADMIN])
    )
    return list((await connection.execute(found.order_by(members.c.user_id))).scalars())


async def count_active(connection: AsyncConnection, roles: frozenset[str]) -> int:
    """How many active members hold any of `roles`. It reads no column that the worker may not."""
    held = members.c.roles.overlap(sorted(roles))
    query = select(func.count()).select_from(members).where(members.c.state == MemberState.ACTIVE.value, held)
    return int((await connection.execute(query)).scalar_one())


async def all_members(connection: AsyncConnection) -> list[Member]:
    """The tenant's whole list, for the comparison with the identity provider (`members_sync`)."""
    return [_member(row) for row in await connection.execute(select(members))]


async def delete_members(connection: AsyncConnection, user_ids: Collection[str]) -> None:
    """Forget these members, as `delete_member`."""
    if user_ids:
        await connection.execute(delete(members).where(members.c.user_id.in_(user_ids)))


async def clear_addresses(connection: AsyncConnection, user_ids: Collection[str]) -> None:
    """Free the addresses of these members, before they are written new ones."""
    if user_ids:
        await connection.execute(update(members).where(members.c.user_id.in_(user_ids)).values(email=null()))


async def put_members(connection: AsyncConnection, tenant_id: UUID, corrected: Sequence[Member]) -> None:
    """Add these members, or replace what the list has of them. The caller holds the lock on each user."""
    if not corrected:
        return
    statement = insert(members)
    kept = ("email", "locale", "roles", "state", "expires_at", "federated")
    await connection.execute(
        statement.on_conflict_do_update(
            index_elements=["tenant_id", "user_id"],
            set_={**{name: statement.excluded[name] for name in kept}, "updated_at": func.now()},
        ),
        [
            {
                "tenant_id": tenant_id,
                "id": each.id,
                "user_id": each.user_id,
                "email": each.email,
                "locale": each.locale,
                "roles": sorted(each.roles),
                "state": each.state.value,
                "expires_at": each.expires_at,
                "federated": each.federated,
            }
            for each in corrected
        ],
    )


async def insert_change(connection: AsyncConnection, tenant_id: UUID, change: MemberChange) -> None:
    await connection.execute(
        insert(member_changes).values(
            tenant_id=tenant_id,
            id=change.id,
            member_id=change.member_id,
            kind=change.kind.value,
            email=change.email,
            locale=change.locale,
            roles=sorted(change.roles) or None,
            roles_before=sorted(change.roles_before) if change.kind is ChangeKind.ROLES else None,
            requested_by=change.requested_by,
            status=change.status.value,
        )
    )


async def get_change(connection: AsyncConnection, change_id: UUID) -> MemberChange | None:
    row = (await connection.execute(select(member_changes).where(member_changes.c.id == change_id))).one_or_none()
    if row is None:
        return None
    return MemberChange(
        id=row.id,
        member_id=row.member_id,
        kind=ChangeKind(row.kind),
        requested_by=row.requested_by,
        created_at=row.created_at,
        status=ChangeStatus(row.status),
        error_code=row.error_code,
        email=row.email,
        locale=row.locale,
        roles=frozenset(row.roles or ()),
        roles_before=frozenset(row.roles_before or ()),
        invited_member=row.member_id if row.invited_at is not None else None,
    )


async def becomes_admin(connection: AsyncConnection, member_id: UUID) -> bool:
    """Whether a change that still runs makes the member a tenant admin."""
    query = select(member_changes.c.id).where(
        member_changes.c.member_id == member_id,
        member_changes.c.status == ChangeStatus.RUNNING.value,
        member_changes.c.roles.contains([TENANT_ADMIN]),
    )
    return (await connection.execute(query.limit(1))).first() is not None


async def mark_invited(connection: AsyncConnection, change_id: UUID, member_id: UUID) -> None:
    """The invitation of a change is written, for this member: an attempt that follows only mails it."""
    await connection.execute(
        update(member_changes)
        .where(member_changes.c.id == change_id)
        .values(member_id=member_id, invited_at=func.now())
    )


async def end_lost_changes(connection: AsyncConnection) -> None:
    """End the changes that outlived their budget: nothing makes them any more, and their address goes."""
    await connection.execute(
        update(member_changes)
        .where(
            member_changes.c.status == ChangeStatus.RUNNING.value,
            member_changes.c.created_at < func.now() - CHANGE_BUDGET,
        )
        .values(status=ChangeStatus.FAILED.value, error_code=CHANGE_LOST, finished_at=func.now(), email=null())
    )


async def finish_change(connection: AsyncConnection, change_id: UUID, *, error_code: str | None) -> None:
    """End a running change, and forget its address. One that has ended stays as it is."""
    status = ChangeStatus.DONE if error_code is None else ChangeStatus.FAILED
    values: dict[str, object] = {"status": status.value, "error_code": error_code, "finished_at": func.now()}
    await connection.execute(
        update(member_changes)
        .where(member_changes.c.id == change_id, member_changes.c.status == ChangeStatus.RUNNING.value)
        .values(email=null(), **values)
    )
