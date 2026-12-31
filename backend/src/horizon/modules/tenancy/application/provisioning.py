"""What tenant admins see of the people that their company's directory provisions (issue #592)."""

from __future__ import annotations

from horizon.core.http.pagination import PageParams
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.tenancy.domain.scim import PeopleCounts, WithAccess
from horizon.modules.tenancy.infrastructure import scim_table


async def count_people(unit_of_work: UnitOfWork, context: TenantContext) -> PeopleCounts:
    async with unit_of_work.transaction(context) as connection:
        return await scim_table.count_by_access(connection)


async def list_with_access(
    unit_of_work: UnitOfWork, context: TenantContext, page: PageParams
) -> tuple[list[WithAccess], str | None]:
    """Who is inactive or deleted at the directory and still has access."""
    async with unit_of_work.transaction(context) as connection:
        return await scim_table.list_with_access(connection, page)
