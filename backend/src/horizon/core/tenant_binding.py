"""Binds a tenant id to one transaction: the only code that sets `app.tenant_id`.

Only `horizon.core.unit_of_work` (with a `TenantContext`) and `horizon.core.provisioning` (for a tenant being
created) may import this module: the import-linter contract `tenant-binding-guarded` enforces it for static
imports under `src/horizon`. Review anything else that calls `set_config('app.tenant_id', ...)`.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from horizon.core.tenant_tables import TENANT_SETTING


@asynccontextmanager
async def bound_transaction(engine: AsyncEngine, tenant_id: UUID) -> AsyncIterator[AsyncConnection]:
    """A transaction in which forced RLS admits only `tenant_id`'s rows. Commits on success, rolls back on error."""
    async with engine.begin() as connection:
        # is_local = true: SET LOCAL. Never a session-level SET, which survives the commit on a pooled connection.
        # So the pool needs no reset on return: commit or rollback already clears the setting (a test checks it).
        await connection.execute(select(func.set_config(TENANT_SETTING, str(tenant_id), True)))
        yield connection
