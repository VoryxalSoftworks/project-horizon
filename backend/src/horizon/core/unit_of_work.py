"""The unit of work: every tenant query runs in a transaction bound to one tenant (08 §4.2).

`UnitOfWork.transaction(context)` opens a transaction and sets `app.tenant_id` with `set_config(..., true)`,
which is `SET LOCAL`: the value ends with the transaction, so a pooled connection never carries a tenant
into the next one. Forced row-level security then limits every statement to that tenant's rows.

Two independent layers fail closed:

1. Here: no transaction without a `TenantContext`, so code cannot forget the tenant.
2. In PostgreSQL: a connection that skips this class has no tenant, and the policy matches no row, so it
   reads nothing and writes nothing.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from horizon.core.errors import HorizonError
from horizon.core.tenancy import TenantContext
from horizon.core.tenant_binding import bound_transaction


class TenantContextMissing(HorizonError):
    """A tenant transaction was asked for without a `TenantContext`."""

    code = "tenant_context_missing"
    status = 500
    title = "Tenant context missing"


class UnitOfWork:
    """Tenant-bound transactions over the process's engine (horizon.core.database.create_database_engine)."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    @property
    def engine(self) -> AsyncEngine:
        """The engine. A connection taken from it directly has no tenant, so RLS shows it no tenant row."""
        return self._engine

    @asynccontextmanager
    async def transaction(self, context: TenantContext) -> AsyncIterator[AsyncConnection]:
        """A transaction that sees and writes only `context`'s rows. Commits on success, rolls back on error."""
        if not isinstance(context, TenantContext):
            raise TenantContextMissing("a tenant transaction needs a TenantContext")
        async with bound_transaction(self._engine, context.tenant_id) as connection:
            yield connection
