"""The accounts of suppliers' people, in a realm of their own (issue #145, ADR-0036): the identity worker's side.

The rows of `suppliers.people` say what to make. Each step starts from the row and can be repeated. An end of access
never waits for this: the database refuses the person from the moment it is written. What is left here is the account,
which goes once no tenant has let the person in, and the address."""

from __future__ import annotations

import logging
from typing import Protocol
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.errors import HorizonError
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.suppliers.application.suppliers import PERSON
from horizon.modules.suppliers.domain.suppliers import Person, Step
from horizon.modules.suppliers.infrastructure import tables
from horizon.modules.tenancy.api import Account, IdentityProviderRefused, InvitationNotPossible

BATCH = 20  # steps of one attempt
GIVE_UP_AFTER = 3  # steps in a row that do not work: it is the identity provider, and not the people
IDLE_SECONDS = 60  # a transaction that waits for the identity provider, before the server ends it
logger = logging.getLogger("horizon.suppliers")


class AccountBeingDeleted(HorizonError):
    """The address has an account that is locked: an operator is deleting it (ADR-0027), or it was disabled."""

    code = "supplier_account_locked"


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
    """Make what the rows ask for, one step after the other. Whether more is left. A step that does not work is put off,
    so that the people behind it have their turn; several in a row raise what the last one did."""
    failed = 0
    for _ in range(BATCH):
        async with unit_of_work.transaction(context) as connection:
            found = await tables.next_step(connection)
            person = None if found is None else await tables.get_person(connection, found[0])
        if found is None or person is None:
            return False
        try:
            await _take(unit_of_work, context, person, found[1], accounts, actor)
        except (HorizonError, IdentityProviderRefused) as error:
            async with unit_of_work.transaction(context) as connection:
                await tables.put_off(connection, person.id)
            logger.warning(
                "supplier person step failed",
                extra={"person": str(person.id), "step": found[1].value, "error_type": type(error).__name__},
            )
            failed += 1
            if failed == GIVE_UP_AFTER:
                raise
        else:
            failed = 0
    return True


async def _take(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    person: Person,
    step: Step,
    accounts: SupplierAccounts,
    actor: Actor,
) -> None:
    if step is Step.FORGET:
        assert person.email is not None  # that is why it is a step
        async with unit_of_work.transaction(context) as connection:
            await forget(connection, person.id, person.person_id, person.email, accounts)
    elif step is Step.END:
        async with unit_of_work.transaction(context) as connection:
            if await tables.end_person(connection, person.id, None):
                await _record(connection, context, "supplier_person.ended", person, actor)
    elif step is Step.FIND_ACCOUNT:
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
            if account is not None and not account.enabled:
                raise AccountBeingDeleted("the account of this address is locked")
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


async def forget(
    connection: AsyncConnection, id_: UUID, person_id: str | None, email: str, accounts: SupplierAccounts
) -> None:
    """After the end of an access: delete the account that no customer has let in, and clear the address. An account
    that was made and never written down is found by the address."""
    await _lock_address(connection, email)
    if person_id is None:
        account = await accounts.find_account(email)
        person_id = None if account is None else str(account.id)
    if person_id is not None and not await tables.has_customers(connection, person_id):
        await accounts.delete_account(UUID(person_id))
    await tables.forget_address(connection, id_)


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
