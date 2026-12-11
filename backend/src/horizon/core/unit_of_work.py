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
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from horizon.core.errors import HorizonError
from horizon.core.tenancy import TenantContext
from horizon.core.tenant_tables import TENANT_SETTING


class TenantContextMissing(HorizonError):
    """A tenant transaction was asked for without a `TenantContext`."""

    code = "tenant_context_missing"


class UnitOfWork:
    """Tenant-bound transactions over the process's engine (horizon.core.database.create_database_engine)."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    @property
    def engine(self) -> AsyncEngine:
        return self._engine

    @asynccontextmanager
    async def transaction(self, context: TenantContext) -> AsyncIterator[AsyncConnection]:
        """A transaction that sees and writes only `context`'s rows. Commits on success, rolls back on error."""
        if not isinstance(context, TenantContext):
            raise TenantContextMissing("a tenant transaction needs a TenantContext")
        async with _tenant_transaction(self._engine, context.tenant_id) as connection:
            yield connection


@asynccontextmanager
async def _tenant_transaction(engine: AsyncEngine, tenant_id: UUID) -> AsyncIterator[AsyncConnection]:
    async with engine.begin() as connection:
        # is_local = true: SET LOCAL. Never a session-level SET, which survives the commit on a pooled connection.
        await connection.execute(select(func.set_config(TENANT_SETTING, str(tenant_id), True)))
        yield connection
