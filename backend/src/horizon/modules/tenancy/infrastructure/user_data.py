"""The SQL of a data subject request: reads, clears and deletes the places of `horizon.core.personal_data`, as the
database role `subject_rt`. A transaction sees only the rows of the tenant it is bound to (forced RLS)."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import CursorResult, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.personal_data import OnDeletion, UserData
from horizon.modules.tenancy.domain.members import ChangeKind
from horizon.modules.tenancy.infrastructure.members_table import member_changes, members


@dataclass(frozen=True, slots=True)
class Person:
    """How a tenant's rows name a user."""

    user_id: str
    email: str | None
    ids: tuple[str, ...]  # the user's id and the ids they have, or had, as a member
    listed: bool  # the tenant's list of members has them now, or a supplier's people

    def binds(self, place: UserData) -> dict[str, object]:
        values: dict[str, object] = {"user": self.user_id, "email": self.email, "ids": list(self.ids)}
        return {name: value for name, value in values.items() if f":{name}" in place.match}


async def person_in_tenant(connection: AsyncConnection, user_id: str, email: str | None) -> Person:
    now = select(members.c.id).where(members.c.user_id == user_id)
    listed = [str(each) for each in (await connection.execute(now)).scalars()]
    # Somebody of a supplier: an account of a realm of their own, so nobody is both (ADR-0036).
    let_in = text("SELECT id, email IS NOT NULL AS reads FROM suppliers.people WHERE person_id = :user")
    accesses = (await connection.execute(let_in, {"user": user_id})).all()
    # A removed member's row is gone; that they once accepted the invitation still says which id it had.
    before = select(member_changes.c.member_id).where(
        member_changes.c.kind == ChangeKind.ACCEPT.value, member_changes.c.requested_by == user_id
    )
    earlier = [str(each) for each in (await connection.execute(before)).scalars()]
    ids = (user_id, *listed, *earlier, *(str(row.id) for row in accesses))
    return Person(user_id, email, tuple(dict.fromkeys(ids)), listed=bool(listed) or any(row.reads for row in accesses))


async def listed_email(connection: AsyncConnection, user_id: str) -> str | None:
    """The address the tenant's list of members, or of suppliers' people, has for the user."""
    found = await connection.execute(
        text(
            "SELECT email FROM tenancy.members WHERE user_id = :user UNION "
            "SELECT email FROM suppliers.people WHERE person_id = :user AND email IS NOT NULL"
        ),
        {"user": user_id},
    )
    email: str | None = found.scalars().first()
    return email


# Every name below is a constant of `horizon.core.personal_data`, never input: the user's values are bound.


async def read_rows(connection: AsyncConnection, place: UserData, person: Person) -> list[dict[str, object]]:
    """What the export shows of a place, the oldest first."""
    columns = ", ".join(place.exports)
    query = f"SELECT {columns} FROM {place.table} WHERE {place.match} ORDER BY {place.exports[0]}"  # noqa: S608
    found = await connection.execute(text(query), person.binds(place))
    return [dict(row) for row in found.mappings()]


async def count_rows(connection: AsyncConnection, place: UserData, person: Person) -> int:
    query = f"SELECT count(*) FROM {place.table} WHERE {place.match}"  # noqa: S608
    count: int = (await connection.execute(text(query), person.binds(place))).scalar_one()
    return count


async def forget_rows(connection: AsyncConnection, place: UserData, person: Person) -> int:
    """Delete the rows, or clear their column; how many."""
    if place.on_deletion is OnDeletion.DELETE:
        statement = f"DELETE FROM {place.table} WHERE {place.match}"  # noqa: S608
    elif place.on_deletion is OnDeletion.CLEAR:
        column = place.clears
        also = f", {place.also}" if place.also else ""
        statement = f"UPDATE {place.table} SET {column} = NULL{also} WHERE ({place.match}) AND {column} IS NOT NULL"  # noqa: S608
    else:
        raise ValueError(f"{place.table} is not deleted")
    done = await connection.execute(text(statement), person.binds(place))
    assert isinstance(done, CursorResult)
    return done.rowcount


async def address_of_another(connection: AsyncConnection, email: str, user_id: str, *, of_suppliers: bool) -> bool:
    """Whether another member of the bound tenant has the address or, for a person of its suppliers, another of them:
    the two have accounts in realms of their own."""
    members_ = "SELECT 1 FROM tenancy.members WHERE email = :email AND user_id <> :user LIMIT 1"
    people = "SELECT 1 FROM suppliers.people WHERE email = :email AND person_id IS DISTINCT FROM :user LIMIT 1"
    found = await connection.execute(text(people if of_suppliers else members_), {"email": email, "user": user_id})
    return found.first() is not None


async def correct_email(connection: AsyncConnection, person: Person, email: str) -> int:
    """Write the new address where the tenant has the user's; how many rows."""
    # The tenant's directory (SCIM) may know them by the old address only: from now on, by the account.
    await connection.execute(
        text(
            "UPDATE tenancy.scim_users SET account_id = :user WHERE id = (SELECT s.id FROM tenancy.scim_users s "
            "JOIN tenancy.members m ON m.user_id = :user AND m.email IN (s.address, lower(s.user_name)) "
            "WHERE s.account_id IS NULL ORDER BY s.address = m.email DESC LIMIT 1) "
            "AND NOT EXISTS (SELECT FROM tenancy.scim_users other WHERE other.account_id = :user)"
        ),
        {"user": person.user_id},
    )
    listed = await connection.execute(
        update(members).where(members.c.user_id == person.user_id).values(email=email, updated_at=func.now())
    )
    asked = await connection.execute(
        text(
            "UPDATE tenancy.member_changes SET email = :email "
            "WHERE CAST(member_id AS text) = ANY(CAST(:ids AS text[])) AND email IS NOT NULL"
        ),
        {"email": email, "ids": list(person.ids)},
    )
    let_in = await connection.execute(
        text("UPDATE suppliers.people SET email = :email WHERE person_id = :user AND email IS NOT NULL"),
        {"email": email, "user": person.user_id},
    )
    done = (listed, asked, let_in)
    return sum(each.rowcount for each in done if isinstance(each, CursorResult))
