"""Creating and reading tenants."""

from __future__ import annotations

import logging

from pydantic import TypeAdapter

from horizon.core.cache import CachedResource, TenantCache
from horizon.core.provisioning import provisioning_transaction
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.tenancy.application.organizations import (
    IdentityProviderRefused,
    OrganizationDirectory,
    claim_organization,
)
from horizon.modules.tenancy.domain.errors import (
    IdentityProviderUnavailable,
    OrganizationConflict,
    TenantNotFound,
    TenantSlugTaken,
)
from horizon.modules.tenancy.domain.tenant import Tenant, valid_name, valid_slug
from horizon.modules.tenancy.infrastructure.tenants_table import insert_tenant, select_tenant

logger = logging.getLogger("horizon.tenancy")

# The tenant's own record, read by request paths for its status: 60 s in the cache. A change to the record
# invalidates it after commit (`TENANT.invalidate`). Creation needs none: a missing tenant is never cached.
TENANT: CachedResource[Tenant] = CachedResource("tenancy.tenant", TypeAdapter(Tenant), ttl=60)


async def create_tenant(
    unit_of_work: UnitOfWork, *, slug: str, name: str, actor: Actor, organizations: OrganizationDirectory
) -> Tenant:
    """Create an active tenant and its organization in the identity provider, the organization first.

    Idempotent per slug and name: a call that failed after the organization was made, or one that succeeded, is
    completed or answered by a call with the same slug and name. Raises InvalidSlug, InvalidTenantName,
    TenantSlugTaken (another tenant has the slug), OrganizationConflict or IdentityProviderUnavailable."""
    slug, name = valid_slug(slug), valid_name(name)
    organization, created = await claim_organization(organizations, slug)
    tenant_id = organization.tenant_id
    if tenant_id is None:  # claim_organization refuses such an organization; this narrows the type
        raise OrganizationConflict("the slug's organization names no tenant id")
    try:
        async with provisioning_transaction(unit_of_work, tenant_id) as connection:
            tenant = await insert_tenant(connection, tenant_id, slug, name)
            await record(connection, tenant_id, actor, "tenant.created", target=("tenant", tenant_id))
    except TenantSlugTaken:
        async with provisioning_transaction(unit_of_work, tenant_id) as connection:
            existing = await select_tenant(connection, tenant_id)
        if existing is not None:
            if existing.slug != slug:
                raise OrganizationConflict("the organization's tenant has another slug") from None
            if existing.name == name:
                return existing  # made before: by an earlier call, or a concurrent one
            raise TenantSlugTaken("the tenant of this slug exists with another name") from None
        if created:  # the slug is another tenant's, which predates its organization: undo this call's one
            try:
                await organizations.delete(organization.id)
            except (IdentityProviderUnavailable, IdentityProviderRefused):
                logger.warning(
                    "an organization made for a taken slug was left", extra={"organization": organization.id}
                )
        raise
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
