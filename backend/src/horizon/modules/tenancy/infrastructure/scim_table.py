"""The table tenancy.scim_users (migration 20261229_1500_scim_users), a tenant table under forced RLS: a transaction
sees only the rows of the tenant it is bound to. The API writes what the tenant's directory sends; the identity worker
(`identity_rt`) writes which account it is, whether SCIM shut it out, and that a change is made.

`changed_at` names a state of a row. The worker locks the row and goes on only if that is still the state it read and
nobody has made it meanwhile (`lock_entry`), so a change that comes while one is made is the next run's."""

from __future__ import annotations

import hashlib
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import datetime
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
    and_,
    any_,
    case,
    cast,
    delete,
    exists,
    false,
    func,
    insert,
    null,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql import ColumnElement

from horizon.core.http.pagination import PageParams, paginate
from horizon.modules.tenancy.domain.members import MemberState
from horizon.modules.tenancy.domain.scim import WAITING, PeopleCounts, Person, ScimUser, WithAccess
from horizon.modules.tenancy.domain.scim_filter import Condition
from horizon.modules.tenancy.infrastructure.members_table import members

metadata = MetaData(schema="tenancy")
scim_users = Table(
    "scim_users",
    metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("user_name", Text),
    Column("address", Text),
    Column("former_address", Text),
    Column("former_since", DateTime(timezone=True)),
    Column("email", Text),
    Column("external_id", Text),
    Column("external_digest", Text),
    Column("given_name", Text),
    Column("family_name", Text),
    Column("display_name", Text),
    Column("active", Boolean, nullable=False),
    Column("account_id", Text),
    Column("shut_out", Boolean, nullable=False),
    Column("refused", Text),
    Column("due", Boolean, nullable=False),
    Column("changed_at", DateTime(timezone=True)),
    Column("created_at", DateTime(timezone=True)),
    Column("updated_at", DateTime(timezone=True)),
    Column("deleted_at", DateTime(timezone=True)),
)
_c = scim_users.c
_LIVE = _c.deleted_at.is_(None)
_WITH_ACCESS = and_(~_c.active, or_(_c.due, _c.refused.is_not(None)))  # as the index `scim_users_with_access`


@dataclass(frozen=True, slots=True)
class Entry:
    """A row as the identity worker reads it."""

    id: UUID
    user_name: str | None = field(repr=False)
    address: str | None = field(repr=False)
    former_address: str | None = field(repr=False)
    external_digest: str | None = field(repr=False)  # of the directory's id for the person, also once they are deleted
    active: bool
    account_id: str | None
    shut_out: bool
    refused: str | None
    changed_at: datetime
    deleted: bool


def _person(row: Row[Any]) -> Person:
    return Person(
        row.user_name, row.external_id, row.email, row.given_name, row.family_name, row.display_name, row.active
    )


def _user(row: Row[Any]) -> ScimUser:
    return ScimUser(row.id, _person(row), row.refused, row.created_at, row.updated_at)


def _entry(row: Row[Any]) -> Entry:
    return Entry(
        row.id,
        row.user_name,
        row.address,
        row.former_address,
        row.external_digest or digest_of(row.external_id),
        row.active,
        row.account_id,
        row.shut_out,
        row.refused,
        row.changed_at,
        row.deleted_at is not None,
    )


def digest_of(external_id: str | None) -> str | None:
    return None if external_id is None else hashlib.sha256(external_id.encode()).hexdigest()


def _values(person: Person) -> dict[str, object]:
    return {
        "user_name": person.user_name,
        "address": person.address,
        "email": person.email,
        "external_id": person.external_id,
        "given_name": person.given_name,
        "family_name": person.family_name,
        "display_name": person.display_name,
        "active": person.active,
    }


# ---- the API ------------------------------------------------------------------------------------------------- #


async def lock_creation(connection: AsyncConnection, tenant_id: UUID) -> None:
    """One person is added at a time per tenant, so that the count holds."""
    key = f"tenancy.scim_users:{tenant_id}"
    await connection.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})


async def count_people(connection: AsyncConnection, conditions: Sequence[Condition] = ()) -> int:
    query = select(func.count()).select_from(scim_users).where(_LIVE, *map(_condition, conditions))
    return int((await connection.execute(query)).scalar_one())


async def read_people(
    connection: AsyncConnection, conditions: Sequence[Condition], *, skip: int, limit: int
) -> list[ScimUser]:
    """In the order they were added. There are at most `MAX_PEOPLE` to skip."""
    query = select(scim_users).where(_LIVE, *map(_condition, conditions)).order_by(_c.id).offset(skip).limit(limit)
    return [_user(row) for row in await connection.execute(query)]


def _condition(each: Condition) -> ColumnElement[bool]:
    """Every attribute that can be asked for; `scim_requests` refuses the others before."""
    value = each.value
    if each.path == "active":
        held = or_(_c.active, _c.refused.is_not(None))  # as `ScimUser.has_access`
        return held if value is True else ~held
    if each.path == "id":
        try:
            return _c.id == UUID(str(value))
        except ValueError:
            return false()
    if each.path == "externalid":
        return _c.external_id == value
    column = _c.address if each.path.startswith("emails") else func.lower(_c.user_name)
    return column == func.lower(value)


async def get_person(connection: AsyncConnection, user_id: UUID, *, lock: bool = False) -> ScimUser | None:
    query = select(scim_users).where(_c.id == user_id, _LIVE)
    row = (await connection.execute(query.with_for_update() if lock else query)).one_or_none()
    return None if row is None else _user(row)


async def deletions_open(connection: AsyncConnection) -> bool:
    """Whether somebody deleted could be the one who is added now, so that the worker has to look."""
    query = select(exists().where(_c.deleted_at.is_not(None), or_(_c.due, _c.shut_out)))
    return bool((await connection.execute(query)).scalar_one())


async def add_person(connection: AsyncConnection, tenant_id: UUID, user_id: UUID, person: Person, *, due: bool) -> None:
    """Raises `IntegrityError` when somebody has the user name or the address."""
    values = {"tenant_id": tenant_id, "id": user_id, "due": due, "changed_at": func.clock_timestamp()}
    await connection.execute(insert(scim_users).values(**_values(person), **values))


async def write_person(connection: AsyncConnection, user_id: UUID, person: Person, *, moved: bool, due: bool) -> None:
    """Replace what is kept of a person. Raises `IntegrityError` as `add_person`. `moved`: to another address, so an
    account that is not known yet is looked for under the earlier one first."""
    values: dict[str, object] = {**_values(person), "updated_at": func.now()}
    if moved:
        first = func.coalesce(_c.former_address, _c.address)
        values["former_address"] = case((_c.account_id.is_(None), first), else_=null())
        since = func.coalesce(_c.former_since, func.clock_timestamp())
        values["former_since"] = case((_c.account_id.is_(None), since), else_=null())
    if due:
        values |= {"due": True, "changed_at": func.clock_timestamp()}
    if person.active:
        values["refused"] = null()
    await connection.execute(update(scim_users).where(_c.id == user_id).values(**values))


async def delete_person(connection: AsyncConnection, user: ScimUser) -> None:
    """Forget the person, but for what the worker needs to shut them out: the account, or else the address. The digest
    says whether somebody added later is the same person."""
    gone = ("user_name", "email", "external_id", "given_name", "family_name", "display_name")
    values: dict[str, object] = dict.fromkeys(gone, null())
    values |= {"active": False, "due": True, "deleted_at": func.now(), "updated_at": func.now()}
    values["external_digest"] = digest_of(user.person.external_id)
    await connection.execute(
        update(scim_users).where(_c.id == user.id).values(**values, changed_at=func.clock_timestamp())
    )


async def anything_due(connection: AsyncConnection) -> bool:
    return bool((await connection.execute(select(exists().where(_c.due)))).scalar_one())


# ---- tenant admins ------------------------------------------------------------------------------------------- #


async def count_by_access(connection: AsyncConnection) -> PeopleCounts:
    listed = select(func.count().filter(_c.active), func.count().filter(~_c.active)).where(_LIVE)
    active, inactive = (await connection.execute(listed)).one()
    kept = select(func.count()).select_from(scim_users).where(_WITH_ACCESS)
    return PeopleCounts(active, inactive, int((await connection.execute(kept)).scalar_one()))


async def list_with_access(connection: AsyncConnection, page: PageParams) -> tuple[list[WithAccess], str | None]:
    """In the order they were added. The address of somebody deleted is the member's: the directory's is forgotten."""
    names = (_c.display_name, _c.given_name, _c.family_name)
    query = (
        select(_c.id, _c.address, *names, _c.deleted_at, _c.changed_at, _c.refused, members.c.email.label("account"))
        .select_from(scim_users.outerjoin(members, members.c.user_id == _c.account_id))
        .where(_WITH_ACCESS)
    )
    rows, cursor = await paginate(connection, query, [_c.id], page, query_id="provisioned-with-access")
    return [
        WithAccess(
            id=row.id,
            email=row.address or row.account,
            name=row.display_name or " ".join(filter(None, (row.given_name, row.family_name))) or None,
            deleted=row.deleted_at is not None,
            asked_at=row.changed_at,
            reason=row.refused or WAITING,
        )
        for row in rows
    ], cursor


# ---- the identity worker --------------------------------------------------------------------------------------- #


async def due_entries(connection: AsyncConnection, limit: int) -> list[Entry]:
    """What is to be made: first who moved to another address, then who goes, then who comes back."""
    order = case((_c.former_address.is_not(None), 0), (~_c.active, 1), else_=2)
    query = select(scim_users).where(_c.due).order_by(order, _c.changed_at).limit(limit)
    return [_entry(row) for row in await connection.execute(query)]


async def get_entry(connection: AsyncConnection, user_id: UUID) -> Entry | None:
    """The person's row, not locked; None for somebody the directory deleted."""
    row = (await connection.execute(select(scim_users).where(_c.id == user_id, _LIVE))).one_or_none()
    return None if row is None else _entry(row)


async def lock_entry(connection: AsyncConnection, entry: Entry) -> Entry | None:
    """The row, locked until the transaction ends. None when it changed since `entry` was read, or another run made it.
    Whoever clears its mark waits meanwhile."""
    same = (_c.id == entry.id, _c.changed_at == entry.changed_at, _c.due)
    row = (await connection.execute(select(scim_users).where(*same).with_for_update())).one_or_none()
    return None if row is None else _entry(row)


async def lock_entry_of_account(connection: AsyncConnection, account_id: str) -> Entry | None:
    """As `lock_entry`, for whoever of the directory has the account."""
    query = select(scim_users).where(_c.account_id == account_id).with_for_update()
    row = (await connection.execute(query)).one_or_none()
    return None if row is None else _entry(row)


async def address_is_anothers(connection: AsyncConnection, address: str, entry_id: UUID) -> bool:
    """Whether the directory has the address for somebody else."""
    query = select(exists().where(_c.address == address, _c.id != entry_id, _LIVE))
    return bool((await connection.execute(query)).scalar_one())


async def address_was_anothers(connection: AsyncConnection, address: str, entry: Entry) -> bool:
    """Whether somebody gave the address up before this person had it, and it is yet to be found out if their account
    has it. Of two who gave it up, the first one goes first, so they never wait for each other."""
    query = select(exists().where(_c.former_address == address, _c.id != entry.id))
    if entry.former_address == address:
        mine = select(_c.former_since).where(_c.id == entry.id).scalar_subquery()
        query = select(exists().where(_c.former_address == address, _c.id != entry.id, _c.former_since < mine))
    return bool((await connection.execute(query)).scalar_one())


async def anybody_inactive(connection: AsyncConnection) -> bool:
    return bool((await connection.execute(select(exists().where(~_c.active)))).scalar_one())


async def write_entry(connection: AsyncConnection, entry: Entry, *, done: bool, **values: object) -> None:
    """Write these values to a row the caller has locked, and whether that was all there was to make."""
    if done:
        values["due"] = False
    await connection.execute(update(scim_users).where(_c.id == entry.id).values(**values))


async def drop_entry(connection: AsyncConnection, entry_id: UUID) -> None:
    await connection.execute(delete(scim_users).where(_c.id == entry_id))


async def make_due_again(
    connection: AsyncConnection, *, accounts: Collection[str], addresses: Collection[str], limit: int
) -> list[Entry]:
    """Everybody inactive whose account is one of these, or has one of these addresses, at most `limit`: they are due
    from now on."""
    held = any_(cast(list(addresses), ARRAY(Text)))
    known = _c.account_id == any_(cast(list(accounts), ARRAY(Text)))
    unknown = and_(_c.account_id.is_(None), or_(_c.address == held, func.lower(_c.user_name) == held))
    some = select(_c.id).where(~_c.active, or_(known, unknown)).order_by(_c.changed_at).limit(limit)
    done = await connection.execute(
        update(scim_users).where(_c.id.in_(some.scalar_subquery())).values(due=True).returning(*scim_users.c)
    )
    return [_entry(row) for row in done]


async def clear_refusals(connection: AsyncConnection, *, but: Collection[str]) -> None:
    """Forget why somebody inactive could not be shut out, unless their account is one of these, which have access."""
    has_access = _c.account_id == any_(cast(list(but), ARRAY(Text)))
    kept = and_(~_c.active, ~_c.due, _c.refused.is_not(None))
    await connection.execute(update(scim_users).where(kept, ~has_access).values(refused=None))


async def clear_marks(connection: AsyncConnection, accounts: Collection[str]) -> None:
    """These accounts are shut out for another reason now: SCIM does not let them back in."""
    if accounts:
        await connection.execute(
            update(scim_users).where(_c.account_id.in_(accounts), _c.shut_out).values(shut_out=False)
        )


async def list_as_active(
    connection: AsyncConnection, account_id: str, roles: frozenset[str], *, federated: bool
) -> None:
    """The member has access again, with the roles that the account holds. Somebody with a Horizon account and no role
    had not accepted their invitation: it reads as one that expired, so a tenant admin can send it again."""
    invited = not roles and not federated
    values: dict[str, object] = {"state": MemberState.INVITED.value, "expires_at": func.now()}
    if not invited:
        values = {"state": MemberState.ACTIVE.value, "roles": sorted(roles)}
    disabled = members.c.state == MemberState.DISABLED.value
    await connection.execute(
        update(members).where(members.c.user_id == account_id, disabled).values(**values, updated_at=func.now())
    )
