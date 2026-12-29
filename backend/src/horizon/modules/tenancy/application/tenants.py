"""Creating and reading tenants."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from uuid import UUID

from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import AsyncConnection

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
    TenantErased,
    TenantNotFound,
    TenantSlugTaken,
)
from horizon.modules.tenancy.domain.tenant import Tenant, valid_name, valid_slug
from horizon.modules.tenancy.infrastructure.tenants_table import insert_tenant, select_tenant

logger = logging.getLogger("horizon.tenancy")

# The tenant's own record, read by request paths for its status: 60 s in the cache. A change to the record
# invalidates it after commit (`TENANT.invalidate`). Creation needs none: a missing tenant is never cached.
TENANT: CachedResource[Tenant] = CachedResource("tenancy.tenant", TypeAdapter(Tenant), ttl=60)

# Makes the key of the tenant with this id, or does nothing when it has one.
type CreateKey = Callable[[UUID], Awaitable[None]]


async def create_tenant(
    unit_of_work: UnitOfWork,
    *,
    slug: str,
    name: str,
    actor: Actor,
    organizations: OrganizationDirectory,
    create_key: CreateKey,
    details: Mapping[str, str] | None = None,
    also: Callable[[AsyncConnection], Awaitable[None]] | None = None,
) -> Tenant:
    """Create an active tenant, with its organization in the identity provider and its encryption key.

    The organization comes first, since it settles the tenant's id. The key is made inside the transaction, after the
    row and before the commit: a taken slug is found before any key is made, and a tenant that can be read has its
    key. A key that cannot be made leaves no tenant, and `create_key`'s error is raised as it is. `details` go with the
    event `tenant.created`: the request it answers, by its id. `also` writes in the transaction that makes the tenant,
    and only there: a call that finds the tenant does not run it.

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
            await record(connection, tenant_id, actor, "tenant.created", target=("tenant", tenant_id), details=details)
            if also is not None:
                await also(connection)
            await create_key(tenant_id)
    except TenantSlugTaken:
        async with provisioning_transaction(unit_of_work, tenant_id) as connection:
            existing = await select_tenant(connection, tenant_id)
        if existing is not None:
            if existing.slug != slug:
                raise OrganizationConflict("the organization's tenant has another slug") from None
            if existing.name == name:  # made before: by an earlier call, or a concurrent one
                await create_key(tenant_id)  # nothing to do, unless the tenant predates tenant keys
                return existing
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


async def refuse_erased(unit_of_work: UnitOfWork, context: TenantContext) -> None:
    """Raise TenantErased when the tenant's data is being erased, or was. For an operator's command that writes for a
    tenant: its other writers lost their access when it was closed (ADR-0026)."""
    async with unit_of_work.transaction(context) as connection:
        await refuse_erased_in(connection, context)


async def refuse_erased_in(connection: AsyncConnection, context: TenantContext) -> None:
    """`refuse_erased` within the transaction that writes. An erasure that begins between this and the commit is not
    seen; what is written then is found by the erasure's next pass, and no certificate is issued before that."""
    tenant = await select_tenant(connection, context.tenant_id)
    if tenant is not None and tenant.status in ("erasing", "erased"):
        raise TenantErased(f"the data of tenant {tenant.id} is being erased, or was: nothing is written for it")
