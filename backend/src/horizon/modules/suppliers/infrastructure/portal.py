"""What the supplier portal asks of the database, as `supplier_rt` (ADR-0036): the functions of `supplier_portal`, for
the person that the transaction names. The database decides what they answer; nothing here filters."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

from sqlalchemy import Row, func, select, text
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.tenancy import TenantContext
from horizon.core.tenant_tables import PERSON_SETTING
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.suppliers.domain.suppliers import CopyLine, Customer, SentCopy


@asynccontextmanager
async def _as_person(connection: AsyncConnection, person_id: str) -> AsyncIterator[AsyncConnection]:
    """`SET LOCAL`: the name ends with the transaction, as the tenant does (horizon.core.tenant_binding)."""
    await connection.execute(select(func.set_config(PERSON_SETTING, person_id, True)))
    yield connection


async def customers(unit_of_work: UnitOfWork, person_id: str) -> list[Customer]:
    """The tenants that let the person in or invited them, by name; at most 50. No tenant is bound: the database binds
    each of the person's in turn."""
    async with unit_of_work.engine.begin() as connection, _as_person(connection, person_id):
        rows = await connection.execute(text("SELECT * FROM supplier_portal.customers()"))
        found = [Customer(**row._mapping) for row in rows]
    return sorted(found, key=lambda each: (each.customer.casefold(), each.tenant_id))


async def accept(unit_of_work: UnitOfWork, context: TenantContext, person_id: str) -> bool:
    return bool(await _value(unit_of_work, context, person_id, "SELECT supplier_portal.accept()"))


async def mark_opened(unit_of_work: UnitOfWork, context: TenantContext, person_id: str, copy_id: UUID) -> bool:
    """Whether the person reads this copy. The first time is recorded."""
    query = "SELECT supplier_portal.mark_opened(:copy)"
    return bool(await _value(unit_of_work, context, person_id, query, copy=copy_id))


async def copies(unit_of_work: UnitOfWork, context: TenantContext, person_id: str) -> list[SentCopy]:
    """Those that the supplier reads now, the newest first."""
    rows = await _rows(unit_of_work, context, person_id, "SELECT * FROM supplier_portal.copies()")
    return [SentCopy(**{**row._mapping, "starts": tuple(row.starts)}) for row in rows]


async def lines(
    unit_of_work: UnitOfWork, context: TenantContext, person_id: str, copy_id: UUID, *, after: int, limit: int
) -> tuple[list[CopyLine], bool]:
    """The lines after `after`, and whether there are more."""
    query = "SELECT * FROM supplier_portal.copy_lines(:copy, :after, :most)"
    rows = await _rows(unit_of_work, context, person_id, query, copy=copy_id, after=after, most=limit + 1)
    return [CopyLine(**row._mapping) for row in rows[:limit]], len(rows) > limit


async def _rows(
    unit_of_work: UnitOfWork, context: TenantContext, person_id: str, query: str, **values: object
) -> list[Row[Any]]:
    async with unit_of_work.transaction(context) as connection, _as_person(connection, person_id):
        return list((await connection.execute(text(query), values)).all())


async def _value(
    unit_of_work: UnitOfWork, context: TenantContext, person_id: str, query: str, **values: object
) -> object:
    [row] = await _rows(unit_of_work, context, person_id, query, **values)
    return row[0]
