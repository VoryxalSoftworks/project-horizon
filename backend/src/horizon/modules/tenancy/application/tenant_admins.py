"""Keeping at least one tenant admin in each tenant (issue #260, 08-multi-tenancy-and-security §3).

Who counts: a user who, in the identity provider, is a member of the tenant's organization, holds `tenant-admin`, is
enabled and has a Horizon account of their own. Somebody who comes through the tenant's own provider does not count
(#37): it can stop working, or take the role away at any sign-in, and then nobody could correct the connection. An
invited member holds no role until they accept, so they do not count. The identity provider is the judge, since
`tenancy.members` can be behind (ADR-0023): the table only says whom to ask about first, and nothing is refused before
every member of the organization was looked at.

A change that can cost the tenant an admin holds the lock on the tenant's admins from this check until its transaction
ends, so two admins who demote each other are decided one after the other. A change that makes someone an admin holds
it too: it can fail and be undone, and until then nobody may count on it. The lock is the last one a change takes,
after the lock on the user and before it writes a row. Its holder reads the other admins without their locks, so it
waits for nobody.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from itertools import batched
from typing import Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.permissions import TENANT_ADMIN
from horizon.core.tenancy import TenantContext
from horizon.modules.tenancy.application.organizations import Account, Organization
from horizon.modules.tenancy.domain.errors import IdentityProviderUnavailable, LastTenantAdmin, UserNotFound
from horizon.modules.tenancy.infrastructure.member_lock import lock_admins
from horizon.modules.tenancy.infrastructure.members_table import active_admins

CHECK_SECONDS = 20  # the most the identity provider may take to say who is an admin
_AT_ONCE = 8  # members asked about at the same time


class AdminDirectory(Protocol):
    """The identity provider's users, as far as telling who is a tenant admin goes."""

    async def organizations_of(self, user_id: UUID) -> list[Organization]:
        """The organizations the user is a member of. Raises `UserNotFound`."""
        ...

    async def roles_of(self, user_id: UUID) -> frozenset[str]:
        """The user's roles of the API."""
        ...

    async def get_account(self, user_id: UUID) -> Account:
        """Raises `UserNotFound`."""
        ...

    async def is_federated(self, user_id: UUID) -> bool:
        """Whether the user signs in through a tenant's identity provider. Raises `UserNotFound`."""
        ...

    async def members_of(self, organization_id: str) -> list[Account]:
        """Every member of the organization."""
        ...


async def keep_an_admin(
    connection: AsyncConnection,
    context: TenantContext,
    organization_id: str,
    user_id: UUID,
    *,
    directory: AdminDirectory,
    idle_seconds: int,
) -> None:
    """Allow a change that takes `tenant-admin`, or the membership, from the user. Raises `LastTenantAdmin` when they
    are the tenant's only admin, and `UserNotFound` or `IdentityProviderUnavailable`.

    The caller holds the lock on the user, has written nothing in this transaction, and makes the change before it
    ends: the lock on the tenant's admins is held until then."""
    try:
        async with asyncio.timeout(CHECK_SECONDS):
            is_admin = await _is_admin(directory, organization_id, user_id)
        if not is_admin:  # nobody else can make them one meanwhile: that takes the lock on the user
            return
        await lock_admins(connection, context.tenant_id, idle_seconds=idle_seconds)
        async with asyncio.timeout(CHECK_SECONDS):
            if await has_admin(connection, organization_id, directory=directory, besides=user_id):
                return
    except TimeoutError as error:
        raise IdentityProviderUnavailable("the identity provider took too long to say who is an admin") from error
    raise LastTenantAdmin(
        "the user is the tenant's last tenant admin: make someone else one first (set-member-roles --role tenant-admin)"
    )


async def has_admin(
    connection: AsyncConnection, organization_id: str, *, directory: AdminDirectory, besides: UUID | None = None
) -> bool:
    """Whether the bound tenant, whose organization this is, has a tenant admin other than `besides`."""
    listed = [UUID(user_id) for user_id in await active_admins(connection)]
    for user_id in listed:
        if user_id != besides and await _is_admin(directory, organization_id, user_id):
            return True
    members = await directory.members_of(organization_id)
    others = [each.id for each in members if each.enabled and each.id != besides]
    return await _any_holds_it(directory, others)


async def _is_admin(directory: AdminDirectory, organization_id: str, user_id: UUID) -> bool:
    try:
        if organization_id not in {each.id for each in await directory.organizations_of(user_id)}:
            return False
        enabled = (await directory.get_account(user_id)).enabled
    except UserNotFound:
        return False
    return enabled and TENANT_ADMIN in await directory.roles_of(user_id) and not await directory.is_federated(user_id)


async def _any_holds_it(directory: AdminDirectory, users: Sequence[UUID]) -> bool:
    for some in batched(users, _AT_ONCE):
        held = await asyncio.gather(*(directory.roles_of(user_id) for user_id in some))
        for user_id, roles in zip(some, held, strict=True):
            if TENANT_ADMIN in roles and not await directory.is_federated(user_id):
                return True
    return False
