"""Creating and reading tenants."""

from __future__ import annotations

from horizon.core.ids import uuid7
from horizon.core.provisioning import provisioning_transaction
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.tenancy.domain.errors import TenantNotFound
from horizon.modules.tenancy.domain.tenant import Tenant, valid_name, valid_slug
from horizon.modules.tenancy.infrastructure.tenants_table import insert_tenant, select_tenant


async def create_tenant(unit_of_work: UnitOfWork, *, slug: str, name: str) -> Tenant:
    """Create an active tenant. Raises InvalidSlug, InvalidTenantName or TenantSlugTaken."""
    slug, name = valid_slug(slug), valid_name(name)
    tenant_id = uuid7()
    async with provisioning_transaction(unit_of_work, tenant_id) as connection:
        return await insert_tenant(connection, tenant_id, slug, name)


async def get_tenant(unit_of_work: UnitOfWork, context: TenantContext) -> Tenant:
    """The context's own tenant. Raises TenantNotFound when it does not exist."""
    async with unit_of_work.transaction(context) as connection:
        tenant = await select_tenant(connection, context.tenant_id)
    if tenant is None:
        raise TenantNotFound("the tenant of this context does not exist")
    return tenant
