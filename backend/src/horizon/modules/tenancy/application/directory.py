"""The directory of tenants, for the internal admin console (issue #114, ADR-0031).

The one read across tenants of this module: who they are, never what they have. It binds no tenant, so what it returns
is up to the database role: every tenant for `console_rt`, none for the others.
"""

from __future__ import annotations

from horizon.core.http.pagination import PageParams
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.tenancy.domain.tenant import Tenant
from horizon.modules.tenancy.infrastructure.tenants_table import select_directory


async def list_tenants(
    unit_of_work: UnitOfWork, page: PageParams, *, prefix: str = ""
) -> tuple[list[Tenant], str | None]:
    """One page of the tenants whose slug starts with `prefix`, by slug, and the cursor of the next."""
    async with unit_of_work.engine.connect() as connection:
        return await select_directory(connection, prefix, page)
