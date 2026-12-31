"""What a tenant's directory asks for over SCIM: the API's side (issue #134, ADR-0033).

The API holds no credential of Keycloak and never asks it, so neither an answer nor its delay tells whether an address
has an account somewhere. It checks what the tenant's own tables can tell and writes the person. A change that touches
their access also makes the tenant's `scim-apply` row of `core.due_work` due, in the same transaction: the scheduler
starts the identity worker for it (`scim_access`), so no change is lost and a burst is made at once."""

from __future__ import annotations

import unicodedata
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import NoReturn
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.ids import uuid7
from horizon.core.schedules import put_due
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.tenancy.application.sso_outsiders import proven_domains
from horizon.modules.tenancy.domain.errors import (
    ScimBusy,
    ScimGroupExists,
    ScimInvalid,
    ScimUserExists,
    ScimUserNotFound,
)
from horizon.modules.tenancy.domain.scim import (
    MAX_PEOPLE,
    SCIM_ITEM,
    SCIM_KIND,
    Person,
    ScimUser,
    is_ours,
)
from horizon.modules.tenancy.domain.scim_filter import Condition
from horizon.modules.tenancy.infrastructure import scim_groups_table, scim_table

Change = Callable[[Person], Person]  # what somebody is after a request, from what they were
LOCK_WAIT = "3s"
TARGET = "scim_user"  # the audit target's type
_TEXTS = frozenset({"id", "username", "externalid", "emails", "emails.value"})


async def create_person(unit_of_work: UnitOfWork, context: TenantContext, person: Person, *, actor: Actor) -> ScimUser:
    """Add a person. Raises `ScimInvalid`, or `ScimUserExists` for a user name or an address that somebody has."""
    user_id, address = uuid7(), person.address
    async with writing(unit_of_work, context) as connection:
        await scim_table.lock_creation(connection, context.tenant_id)
        if await scim_table.count_people(connection) >= MAX_PEOPLE:
            raise ScimInvalid(f"at most {MAX_PEOPLE} users are provisioned", "tooMany")
        await _check_domain(connection, address)
        due = not person.active or await scim_table.deletions_open(connection)
        await scim_table.add_person(connection, context.tenant_id, user_id, person, due=due)
        await _recorded(connection, context, actor, "scim.user_created", user_id, active=int(person.active))
        if due:
            await wake(connection, context)
        return await _existing(connection, user_id)


async def change_person(
    unit_of_work: UnitOfWork, context: TenantContext, user_id: UUID, change: Change, *, actor: Actor
) -> ScimUser:
    """Make the person what `change` returns for what they are. One that changes nothing writes nothing. Raises
    `ScimUserNotFound`, `ScimInvalid` or `ScimUserExists`."""
    async with writing(unit_of_work, context) as connection:
        user = await _existing(connection, user_id, lock=True)
        person = change(user.person)
        changed = person.changed(user.person)
        if not changed:
            return user
        moved = person.address != user.person.address
        returns = person.active and not user.person.active
        if person.active and (moved or returns):  # nobody stays in for having moved
            await _check_domain(connection, person.address)
        due = moved or "active" in changed
        await scim_table.write_person(connection, user_id, person, moved=moved, due=due)
        names = ",".join(sorted(changed))  # which attributes, never what they say
        await _recorded(
            connection, context, actor, "scim.user_changed", user_id, attributes=names, active=int(person.active)
        )
        if due:
            await wake(connection, context)
        return await _existing(connection, user_id)


async def delete_person(unit_of_work: UnitOfWork, context: TenantContext, user_id: UUID, *, actor: Actor) -> None:
    """Forget a person and end their access. Raises `ScimUserNotFound`, also for one deleted before."""
    async with writing(unit_of_work, context) as connection:
        user = await _existing(connection, user_id, lock=True)
        await scim_table.delete_person(connection, user)
        await scim_groups_table.leave_groups(connection, user_id)
        await _recorded(connection, context, actor, "scim.user_deleted", user_id)
        await wake(connection, context)


async def read_person(unit_of_work: UnitOfWork, context: TenantContext, user_id: UUID) -> ScimUser:
    async with unit_of_work.transaction(context) as connection:
        return await _existing(connection, user_id)


async def find_people(
    unit_of_work: UnitOfWork, context: TenantContext, conditions: Sequence[Condition], *, skip: int, limit: int
) -> tuple[list[ScimUser], int]:
    """A page of the people for whom every condition holds, and how many they are. Raises `ScimInvalid`."""
    for each in conditions:
        _check_condition(each)
    if not all(is_ours(each.inside) for each in conditions):
        return [], 0  # an address of another kind than Horizon keeps: nobody has one
    async with unit_of_work.transaction(context) as connection:
        total = await scim_table.count_people(connection, conditions)
        if limit == 0 or skip >= total:
            return [], total
        return await scim_table.read_people(connection, conditions, skip=skip, limit=limit), total


def _check_condition(each: Condition) -> None:
    if each.path == "active":
        if not isinstance(each.value, bool):
            raise ScimInvalid("`active` is true or false", "invalidFilter")
        return
    if each.path not in _TEXTS or (each.inside and each.path != "emails.value"):
        raise ScimInvalid(
            "users are found by `id`, `userName`, `externalId`, `active` and `emails.value`", "invalidFilter"
        )
    if not isinstance(each.value, str) or any(unicodedata.category(mark) in ("Cc", "Cs") for mark in each.value):
        raise ScimInvalid("the value is not a text", "invalidFilter")


async def _check_domain(connection: AsyncConnection, address: str) -> None:
    """The same answer whatever is known of the address. Raises `ScimInvalid`."""
    if address.rpartition("@")[2] not in await proven_domains(connection):
        raise ScimInvalid("the user's e-mail address is not in a domain that the company proved in Horizon")


async def _existing(connection: AsyncConnection, user_id: UUID, *, lock: bool = False) -> ScimUser:
    user = await scim_table.get_person(connection, user_id, lock=lock)
    if user is None:
        raise ScimUserNotFound("no such user")
    return user


async def _recorded(
    connection: AsyncConnection, context: TenantContext, actor: Actor, action: str, user_id: UUID, **details: str | int
) -> None:
    await record(connection, context.tenant_id, actor, action, target=(TARGET, user_id), details=details)


async def wake(connection: AsyncConnection, context: TenantContext) -> None:
    """Have the scheduler start the identity worker for the tenant."""
    await put_due(connection, context.tenant_id, SCIM_KIND, SCIM_ITEM, datetime.now(UTC))


@asynccontextmanager
async def writing(
    unit_of_work: UnitOfWork, context: TenantContext, *, exists: ScimUserExists | ScimGroupExists | None = None
) -> AsyncIterator[AsyncConnection]:
    """A transaction that waits a moment only for a person whose change is being made: the worker keeps the row locked
    while Keycloak answers, and a directory that asks again and again must not take the API's connections. `exists` is
    raised for what is there already."""
    try:
        async with unit_of_work.transaction(context) as connection:
            await connection.execute(text("SELECT set_config('lock_timeout', :wait, true)"), {"wait": LOCK_WAIT})
            yield connection
    except DBAPIError as error:
        if getattr(error.orig, "sqlstate", None) == "55P03":
            raise ScimBusy("a change of this user, or of the groups, is being made; try again") from None
        if not isinstance(error, IntegrityError):
            raise
        _refuse(error, exists)


def _refuse(error: IntegrityError, exists: ScimUserExists | ScimGroupExists | None) -> NoReturn:
    if getattr(error.orig, "sqlstate", None) != "23505":
        raise error
    # `from None`: the database's error names the address.
    raise exists or ScimUserExists("another user has this `userName` or this e-mail address") from None
