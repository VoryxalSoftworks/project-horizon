"""Closing a tenant that leaves, and reopening it (ADR-0026, 08-multi-tenancy-and-security §8).

Closing ends the tenant's access and deletes nothing. The database moves its status and sets the earliest erasure date.
From then on its API keys and Bridge Agents are refused and the scheduler starts nothing for it but the daily audit.
Its organization is disabled in the identity provider and its members' sessions end, so the last access token dies
within 5 minutes. Keys, agents and schedules are left as they are, which is why reopening brings them all back.

The database changes first, in both directions: it decides what the tenant is, and the identity provider follows. A
command that stopped in between is completed by the same command again, which records nothing twice.
"""

from __future__ import annotations

import contextlib
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.ids import uuid7
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.tenancy.application.organizations import Account, Organization
from horizon.modules.tenancy.domain.closing import Closing, valid_reference
from horizon.modules.tenancy.domain.errors import (
    ClosingChanged,
    TenantNotActive,
    TenantNotClosed,
    TenantNotFound,
    TenantSlugMismatch,
    UserNotFound,
)
from horizon.modules.tenancy.domain.tenant import Tenant, TenantStatus
from horizon.modules.tenancy.infrastructure.closings_table import insert_closing, last_closing, lock_closing, reopen
from horizon.modules.tenancy.infrastructure.member_lock import lock_sso
from horizon.modules.tenancy.infrastructure.tenants_table import select_tenant


class ClosingDirectory(Protocol):
    """The identity provider's organizations and sessions, as closing a tenant needs them."""

    async def organization_of_tenant(self, tenant_id: UUID) -> Organization | None:
        """The organization whose `tenant_id` is this tenant, disabled or not."""
        ...

    async def enable_organization(self, organization_id: str, *, enabled: bool) -> None:
        """Let the organization's members sign in to it, or not. Everything else about it stays."""
        ...

    async def members_of(self, organization_id: str) -> Sequence[Account]: ...

    async def end_sessions(self, user_id: UUID) -> None:
        """End every session of the user, which revokes its refresh tokens. Raises `UserNotFound`."""
        ...


@dataclass(frozen=True, slots=True)
class Closed:
    closing: Closing
    members: int  # whose sessions ended


async def close_tenant(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    *,
    slug: str,
    reference: str,
    actor: Actor,
    directory: ClosingDirectory,
) -> Closed:
    """End the access of the context's tenant and start its waiting period. `slug` must be the tenant's own, so a
    mistyped id closes nobody. A tenant closed before keeps its closing and its date; the rest is done again.

    Raises InvalidReference, TenantNotFound, TenantSlugMismatch or TenantNotActive before anything changes. After an
    IdentityProviderUnavailable the tenant is closed and its users may still be in: run it again. ClosingChanged says
    that a concurrent command reopened it."""
    reference, tenant_id = valid_reference(reference), context.tenant_id
    organization = await _organization(directory, tenant_id)
    async with unit_of_work.transaction(context) as connection:
        await lock_closing(connection, tenant_id)
        tenant = await _tenant(connection, tenant_id, slug)
        closing = await last_closing(connection, tenant_id)
        if tenant.status == "active":
            closing = await insert_closing(connection, tenant_id, uuid7(), reference)
            details = {"closing_id": str(closing.id), "erase_after": closing.erase_after.isoformat()}
            await record(connection, tenant_id, actor, "tenant.closed", target=("tenant", tenant_id), details=details)
        elif tenant.status != "closing" or closing is None:
            raise TenantNotActive(f"the tenant is {tenant.status}")
    await _enable(unit_of_work, context, directory, organization, enabled=False)
    members = await directory.members_of(organization.id)
    for member in members:
        with contextlib.suppress(UserNotFound):  # deleted meanwhile: no session is left
            await directory.end_sessions(member.id)
    await _still(unit_of_work, context, "closing")
    return Closed(closing, len(members))


async def reopen_tenant(
    unit_of_work: UnitOfWork, context: TenantContext, *, slug: str, actor: Actor, directory: ClosingDirectory
) -> bool:
    """Undo the closing of the context's tenant. `False` when it was reopened before; its organization is enabled all
    the same, which completes a command that stopped half way.

    Raises TenantNotFound, TenantSlugMismatch or TenantNotClosed before anything changes; IdentityProviderUnavailable
    and ClosingChanged as `close_tenant`."""
    tenant_id = context.tenant_id
    organization = await _organization(directory, tenant_id)
    async with unit_of_work.transaction(context) as connection:
        await lock_closing(connection, tenant_id)
        await _tenant(connection, tenant_id, slug)
        closing = await last_closing(connection, tenant_id)
        if closing is None:
            raise TenantNotClosed("the tenant was never closed")
        reopened = closing.reopened_at is None
        if reopened:
            await reopen(connection, tenant_id, closing.id)
            details = {"closing_id": str(closing.id)}
            await record(connection, tenant_id, actor, "tenant.reopened", target=("tenant", tenant_id), details=details)
    await _enable(unit_of_work, context, directory, organization, enabled=True)
    await _still(unit_of_work, context, "active")
    return reopened


async def _enable(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    directory: ClosingDirectory,
    organization: Organization,
    *,
    enabled: bool,
) -> None:
    """Keycloak replaces an organization as a whole, so its domains (#37) and this never change at the same time."""
    async with unit_of_work.transaction(context) as connection:
        await lock_sso(connection, context.tenant_id, idle_seconds=60)
        await directory.enable_organization(organization.id, enabled=enabled)


async def _organization(directory: ClosingDirectory, tenant_id: UUID) -> Organization:
    organization = await directory.organization_of_tenant(tenant_id)
    if organization is None:
        raise TenantNotFound("no organization names this tenant")
    return organization


async def _tenant(connection: AsyncConnection, tenant_id: UUID, slug: str) -> Tenant:
    tenant = await select_tenant(connection, tenant_id)
    if tenant is None:
        raise TenantNotFound("there is no such tenant")
    if tenant.slug != slug:
        raise TenantSlugMismatch("the slug is not this tenant's")
    return tenant


async def _still(unit_of_work: UnitOfWork, context: TenantContext, status: TenantStatus) -> None:
    """The identity provider was changed outside the transaction: another command may have run in between."""
    async with unit_of_work.transaction(context) as connection:
        tenant = await select_tenant(connection, context.tenant_id)
    if tenant is None or tenant.status != status:
        raise ClosingChanged("another command changed the tenant meanwhile: run the one that should hold again")
