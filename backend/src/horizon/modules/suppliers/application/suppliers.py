"""Suppliers and the people who come in for them: the API's side (issue #145, ADR-0036). A tenant admin lets people in;
a supply planner decides what they see (`shares`). The identity worker makes the accounts (`accounts`)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.pagination import PageParams
from horizon.core.ids import uuid7
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.suppliers.domain.errors import (
    SupplierAddressNotPossible,
    SupplierCodeTaken,
    SupplierLimitReached,
    SupplierNotFound,
    SupplierPersonExists,
    SupplierPersonNotFound,
)
from horizon.modules.suppliers.domain.suppliers import MAX_PEOPLE, MAX_SUPPLIERS, Person, PersonState, Supplier
from horizon.modules.suppliers.infrastructure import tables

SUPPLIER, PERSON = "supplier", "supplier_person"  # the audit targets' types
OfTheCompany = Callable[[AsyncConnection, str], Awaitable[bool]]  # whether an address is the tenant's own


async def list_suppliers(
    unit_of_work: UnitOfWork, context: TenantContext, page: PageParams, *, ended: bool
) -> tuple[list[Supplier], str | None]:
    async with unit_of_work.transaction(context) as connection:
        return await tables.list_suppliers(connection, page, ended=ended)


async def get_supplier(unit_of_work: UnitOfWork, context: TenantContext, supplier_id: UUID) -> Supplier:
    async with unit_of_work.transaction(context) as connection:
        found = await tables.get_supplier(connection, supplier_id)
    if found is None:
        raise SupplierNotFound("no such supplier")
    return found


async def create_supplier_in(
    connection: AsyncConnection, context: TenantContext, code: str, name: str, *, actor: Actor
) -> Supplier:
    """Raises SupplierCodeTaken or SupplierLimitReached."""
    await tables.lock_suppliers(connection, context.tenant_id)
    if await tables.count_suppliers(connection) >= MAX_SUPPLIERS:
        raise SupplierLimitReached(f"a tenant has at most {MAX_SUPPLIERS} suppliers in use")
    if await tables.code_taken(connection, code):
        raise SupplierCodeTaken("another supplier has this code")
    supplier_id = uuid7()
    await tables.insert_supplier(connection, context.tenant_id, supplier_id, code, name, actor.id)
    await record(connection, context.tenant_id, actor, "supplier.created", target=(SUPPLIER, supplier_id))
    return await in_use(connection, supplier_id)


async def change_supplier(
    unit_of_work: UnitOfWork, context: TenantContext, supplier_id: UUID, code: str, name: str, *, actor: Actor
) -> Supplier:
    """Raises SupplierNotFound or SupplierCodeTaken."""
    async with unit_of_work.transaction(context) as connection:
        await tables.lock_suppliers(connection, context.tenant_id)
        await in_use(connection, supplier_id)
        if await tables.code_taken(connection, code, but=supplier_id):
            raise SupplierCodeTaken("another supplier has this code")
        await tables.rename_supplier(connection, supplier_id, code, name)
        await record(connection, context.tenant_id, actor, "supplier.changed", target=(SUPPLIER, supplier_id))
        return await in_use(connection, supplier_id)


async def end_supplier(unit_of_work: UnitOfWork, context: TenantContext, supplier_id: UUID, *, actor: Actor) -> None:
    """End the supplier with everything of it: its people lose their access and its copies are withdrawn. Raises
    SupplierNotFound, also for one that has ended."""
    async with unit_of_work.transaction(context) as connection:
        await tables.lock_suppliers(connection, context.tenant_id)
        supplier = await in_use(connection, supplier_id)
        await tables.end_supplier(connection, supplier_id, actor.id)
        details = {"people": supplier.people, "shares": supplier.shares}
        await record(
            connection, context.tenant_id, actor, "supplier.ended", target=(SUPPLIER, supplier_id), details=details
        )


async def list_people(
    unit_of_work: UnitOfWork, context: TenantContext, supplier_id: UUID, page: PageParams
) -> tuple[list[Person], str | None]:
    """Raises SupplierNotFound."""
    async with unit_of_work.transaction(context) as connection:
        if await tables.get_supplier(connection, supplier_id) is None:
            raise SupplierNotFound("no such supplier")
        return await tables.list_people(connection, supplier_id, page)


async def invite_in(
    connection: AsyncConnection,
    context: TenantContext,
    supplier_id: UUID,
    email: str,
    locale: str,
    *,
    of_the_company: OfTheCompany,
    actor: Actor,
) -> Person:
    """Ask for an invitation. `email` is in its normal form. The answer never says whether the address has an account.
    Raises SupplierNotFound, SupplierAddressNotPossible, SupplierPersonExists or SupplierLimitReached."""
    await tables.lock_suppliers(connection, context.tenant_id)
    await in_use(connection, supplier_id)
    if await of_the_company(connection, email):
        raise SupplierAddressNotPossible("the address is the company's own: invite its people as members")
    before = await tables.going_person_of(connection, email)
    if before is not None:
        if not before.over(datetime.now(UTC)):
            raise SupplierPersonExists("this address has access already, or an invitation")
        # Its time is over, and nobody has written that down.
        await tables.end_person(connection, before.id, None)
        await _record(connection, context, "supplier_person.ended", before.id, before.supplier_id, actor)
    if await tables.count_people(connection, supplier_id) >= MAX_PEOPLE:
        raise SupplierLimitReached(f"a supplier has at most {MAX_PEOPLE} people")
    id_ = uuid7()
    await tables.insert_person(connection, context.tenant_id, id_, supplier_id, email, locale, actor.id)
    await _record(connection, context, "supplier_person.invited", id_, supplier_id, actor)
    return await _person(connection, supplier_id, id_)


async def renew(
    unit_of_work: UnitOfWork, context: TenantContext, supplier_id: UUID, id_: UUID, *, actor: Actor
) -> Person:
    """A year of access from now on, for a person who has it. Raises SupplierPersonNotFound."""
    async with unit_of_work.transaction(context) as connection:
        await tables.lock_suppliers(connection, context.tenant_id)
        person = await _person(connection, supplier_id, id_)
        if person.state(datetime.now(UTC)) is not PersonState.ACTIVE:
            raise SupplierPersonNotFound("nobody with access has this id")
        await tables.renew_person(connection, id_)
        await _record(connection, context, "supplier_person.renewed", id_, supplier_id, actor)
        return await _person(connection, supplier_id, id_)


async def end_person(
    unit_of_work: UnitOfWork, context: TenantContext, supplier_id: UUID, id_: UUID, *, actor: Actor
) -> None:
    """End the access, or the invitation, now. Raises SupplierPersonNotFound, also for one that has ended."""
    async with unit_of_work.transaction(context) as connection:
        await tables.lock_suppliers(connection, context.tenant_id)
        await _person(connection, supplier_id, id_)
        if not await tables.end_person(connection, id_, actor.id):
            raise SupplierPersonNotFound("this access has ended")
        await _record(connection, context, "supplier_person.ended", id_, supplier_id, actor)


async def in_use(connection: AsyncConnection, supplier_id: UUID) -> Supplier:
    """Raises SupplierNotFound."""
    found = await tables.get_supplier(connection, supplier_id)
    if found is None or found.ended_at is not None:
        raise SupplierNotFound("no supplier in use has this id")
    return found


async def _person(connection: AsyncConnection, supplier_id: UUID, id_: UUID) -> Person:
    found = await tables.get_person(connection, id_)
    if found is None or found.supplier_id != supplier_id:
        raise SupplierPersonNotFound("no person of this supplier has this id")
    return found


async def _record(
    connection: AsyncConnection, context: TenantContext, action: str, id_: UUID, supplier_id: UUID, actor: Actor
) -> None:
    details = {"supplier_id": str(supplier_id)}
    await record(connection, context.tenant_id, actor, action, target=(PERSON, id_), details=details)
