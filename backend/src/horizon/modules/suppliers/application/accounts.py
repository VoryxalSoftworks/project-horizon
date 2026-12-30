"""The accounts of suppliers' people, in a realm of their own (issue #145, ADR-0036): the identity worker's side.

The rows of `suppliers.people` say what to make. Each step starts from the row and can be repeated. An end of access
never waits for this: the database refuses the person from the moment it is written. What is left here is the account,
which goes once no tenant has let the person in, and the address."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.suppliers.application.suppliers import PERSON
from horizon.modules.suppliers.domain.suppliers import Person
from horizon.modules.suppliers.infrastructure import tables
from horizon.modules.tenancy.api import Account, InvitationNotPossible

BATCH = 20  # people of one tenant that one attempt sees to
IDLE_SECONDS = 60  # a transaction that waits for the identity provider, before the server ends it


class SupplierAccounts(Protocol):
    """The realm of suppliers' people. Raises IdentityProviderUnavailable, which a retry gets past."""

    async def find_account(self, email: str) -> Account | None: ...

    async def create_account(self, email: str, locale: str) -> UUID:
        """Raises InvitationNotPossible for an address that the identity provider does not take."""
        ...

    async def mail_access_link(self, user_id: UUID) -> None: ...

    async def delete_account(self, user_id: UUID) -> None:
        """One already gone is no error."""
        ...


async def see_to_people(
    unit_of_work: UnitOfWork, context: TenantContext, *, accounts: SupplierAccounts, actor: Actor
) -> bool:
    """Make what the rows ask for, one person after the other. Whether more is left."""
    for _ in range(BATCH):
        async with unit_of_work.transaction(context) as connection:
            id_ = await tables.next_undone(connection)
            person = None if id_ is None else await tables.get_person(connection, id_)
        if person is None:
            return False
        await _see_to(unit_of_work, context, person, accounts, actor)
    return True


async def _see_to(
    unit_of_work: UnitOfWork, context: TenantContext, person: Person, accounts: SupplierAccounts, actor: Actor
) -> None:
    if person.ended_at is not None:
        await _forget(unit_of_work, context, person, accounts)
    elif person.over(datetime.now(UTC)):
        async with unit_of_work.transaction(context) as connection:
            if await tables.end_person(connection, person.id, None):
                await _record(connection, context, "supplier_person.ended", person, actor)
    elif person.person_id is None:
        await _find_account(unit_of_work, context, person, accounts, actor)
    else:
        await accounts.mail_access_link(UUID(person.person_id))
        async with unit_of_work.transaction(context) as connection:
            await tables.mark_mailed(connection, person.id)


async def _find_account(
    unit_of_work: UnitOfWork, context: TenantContext, person: Person, accounts: SupplierAccounts, actor: Actor
) -> None:
    """Under a lock on the address, which whoever deletes an account takes too: an account is not deleted between the
    moment it is found and the one it has a customer again."""
    assert person.email is not None  # a check of the table, for one that has not ended
    async with unit_of_work.transaction(context) as connection:
        await _lock_address(connection, person.email)
        account_id: UUID | None = None
        try:
            account = await accounts.find_account(person.email)
            account_id = await accounts.create_account(person.email, person.locale) if account is None else account.id
        except InvitationNotPossible:
            pass
        # An account whose address was changed can have access here already, under the one it had.
        if account_id is None or await tables.has_access(connection, str(account_id)):
            await tables.fail_person(connection, person.id, "address_not_possible")
            await _record(connection, context, "supplier_person.failed", person, actor)
        elif not await tables.give_account(connection, person.id, str(account_id)):  # it was ended meanwhile
            if not await tables.has_customers(connection, str(account_id)):
                await accounts.delete_account(account_id)


async def _forget(unit_of_work: UnitOfWork, context: TenantContext, person: Person, accounts: SupplierAccounts) -> None:
    if person.email is None:
        return
    async with unit_of_work.transaction(context) as connection:
        await _lock_address(connection, person.email)
        if person.person_id is not None and not await tables.has_customers(connection, person.person_id):
            await accounts.delete_account(UUID(person.person_id))
        await tables.forget_address(connection, person.id)


async def _lock_address(connection: AsyncConnection, email: str) -> None:
    """Until this transaction ends, no other of any tenant finds, makes or deletes the address's account."""
    idle = {"idle": f"{IDLE_SECONDS}s"}
    await connection.execute(text("SELECT set_config('idle_in_transaction_session_timeout', :idle, true)"), idle)
    key = {"key": f"suppliers.address:{email}"}
    await connection.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), key)


async def _record(
    connection: AsyncConnection, context: TenantContext, action: str, person: Person, actor: Actor
) -> None:
    details = {"supplier_id": str(person.supplier_id)}
    await record(connection, context.tenant_id, actor, action, target=(PERSON, person.id), details=details)
