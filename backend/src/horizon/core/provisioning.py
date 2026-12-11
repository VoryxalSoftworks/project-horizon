"""The transaction that creates a tenant, the one place that binds a tenant without a `TenantContext`.

A tenant being created has no verified credential yet, so none of the three places of 08 §4.1 can make its
context. This transaction binds the new id for one transaction, so the tenants table's `WITH CHECK` admits
exactly that row, and it never builds a `TenantContext`.

Only `horizon.modules.tenancy.application` may import this module: the import-linter contract
`provisioning-only-in-tenancy` enforces it.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.unit_of_work import UnitOfWork, _tenant_transaction


@asynccontextmanager
async def provisioning_transaction(unit_of_work: UnitOfWork, new_tenant_id: UUID) -> AsyncIterator[AsyncConnection]:
    """A transaction bound to the tenant being created, `new_tenant_id`, and to nothing else."""
    async with _tenant_transaction(unit_of_work.engine, new_tenant_id) as connection:
        yield connection
