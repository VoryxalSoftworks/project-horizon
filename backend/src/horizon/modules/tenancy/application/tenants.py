"""Creating and reading tenants."""

from __future__ import annotations

from pydantic import TypeAdapter

from horizon.core.cache import CachedResource, TenantCache
from horizon.core.ids import uuid7
from horizon.core.provisioning import provisioning_transaction
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.tenancy.domain.errors import TenantNotFound
from horizon.modules.tenancy.domain.tenant import Tenant, valid_name, valid_slug
from horizon.modules.tenancy.infrastructure.tenants_table import insert_tenant, select_tenant

# The tenant's own record, read by request paths for its status: 60 s in the cache. A change to the record
# invalidates it after commit (`TENANT.invalidate`). Creation needs none: a missing tenant is never cached.
TENANT: CachedResource[Tenant] = CachedResource("tenancy.tenant", TypeAdapter(Tenant), ttl=60)


async def create_tenant(unit_of_work: UnitOfWork, *, slug: str, name: str, actor: Actor) -> Tenant:
    """Create an active tenant. Raises InvalidSlug, InvalidTenantName or TenantSlugTaken."""
    slug, name = valid_slug(slug), valid_name(name)
    tenant_id = uuid7()
    async with provisioning_transaction(unit_of_work, tenant_id) as connection:
        tenant = await insert_tenant(connection, tenant_id, slug, name)
        await record(connection, tenant_id, actor, "tenant.created", target=("tenant", tenant_id))
    return tenant


async def get_tenant(unit_of_work: UnitOfWork, context: TenantContext, cache: TenantCache | None = None) -> Tenant:
    """The context's own tenant, from the tenant cache when one is given. Raises TenantNotFound when it does not
    exist (never cached, so the tenant is found as soon as it is created)."""

    async def load() -> Tenant:
        async with unit_of_work.transaction(context) as connection:
            tenant = await select_tenant(connection, context.tenant_id)
        if tenant is None:
            raise TenantNotFound("the tenant of this context does not exist")
        return tenant

    if cache is None:
        return await load()
    return await cache.get(TENANT, context, load=load)
