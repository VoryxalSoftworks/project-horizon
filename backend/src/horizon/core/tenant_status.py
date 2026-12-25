"""Whether a tenant is active, for the places that let one in or start its work (ADR-0026).

A tenant being closed keeps its data and loses its access. Each place asks with the read it already makes, so a request
gains no query. Anything but `active` is refused, and so is a tenant without a row.
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import Column, ColumnElement, MetaData, Table, Text, Uuid, select

from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork

ACTIVE = "active"
_tenants = Table("tenants", MetaData(schema="tenancy"), Column("id", Uuid), Column("status", Text))


def is_active(tenant_id: ColumnElement[UUID] | UUID) -> ColumnElement[bool]:
    """The SQL condition that this tenant is active. Row-level security shows only the bound tenant."""
    active = select(_tenants.c.id).where(_tenants.c.id == tenant_id, _tenants.c.status == ACTIVE)
    return active.exists()  # reads only the two columns that the gateway's role may


async def tenant_is_active(unit_of_work: UnitOfWork, context: TenantContext) -> bool:
    async with unit_of_work.transaction(context) as connection:
        return bool((await connection.execute(select(is_active(context.tenant_id)))).scalar_one())
