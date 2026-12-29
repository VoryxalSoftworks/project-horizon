"""Ending a user's access: deactivating them, or removing them from one tenant (08-multi-tenancy-and-security §2).

Access tokens are verified locally and live at most 5 minutes with the API's clock skew (realm
`accessTokenLifespan` plus `LEEWAY` of `horizon.core.http.access_tokens`), so what is revoked at once is what
would make new ones: the user's sessions and refresh tokens. Both commands therefore end every session of the user
in the identity provider, after disabling the user or removing the membership. Sessions are per user, not per
organization: removing one membership signs the user out of every tenant.

A removal holds the lock on the user that role changes and invitations take, so it never interleaves with one.

The identity provider is changed first, then the audit log, one event per tenant concerned. Both are idempotent:
a call that failed in between is completed by the same call again, which records the events again. A removal finds
no membership on such a retry, so it still ends the sessions and records `member.removed` with `membership: absent`;
the same holds for a user who was never a member of the tenant named. Removing a managed member (one the tenant's
identity provider brought in) is refused: Keycloak would delete the user from every tenant. So is removing the tenant's
last tenant admin (`tenant_admins`).

A deactivation is never refused: it stops an account that was taken over. It names the tenants it leaves without a
tenant admin. A disabled admin does not count as one, so they can then be removed.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.permissions import TENANT_ADMIN
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.tenancy.application.organizations import IdentityProviderRefused, Organization
from horizon.modules.tenancy.application.tenant_admins import CHECK_SECONDS, AdminDirectory, has_admin, keep_an_admin
from horizon.modules.tenancy.domain.errors import IdentityProviderUnavailable, TenancyError, TenantNotFound
from horizon.modules.tenancy.infrastructure.member_lock import lock_admins, lock_user
from horizon.modules.tenancy.infrastructure.members_table import delete_member, disable_member
from horizon.modules.tenancy.infrastructure.scim_table import clear_marks

logger = logging.getLogger("horizon.tenancy")

CHANGE_SECONDS = 20  # the most the identity provider may take to remove a member
IDLE_SECONDS = CHECK_SECONDS + 2 * CHANGE_SECONDS  # so the locks outlive it


class MemberDirectory(AdminDirectory, Protocol):
    """The identity provider's users and memberships, as revocation needs them."""

    async def organization_of_tenant(self, tenant_id: UUID) -> Organization | None:
        """The organization whose `tenant_id` is this tenant. Raises `OrganizationConflict` for several."""
        ...

    async def remove_member(self, organization_id: str, user_id: UUID) -> bool:
        """Remove the membership; `False` when there was none. Raises `ManagedMember` for a member the
        organization's identity provider brought in."""
        ...

    async def disable_user(self, user_id: UUID) -> None:
        """The user can no longer sign in or refresh a token. Raises `UserNotFound`."""
        ...

    async def end_sessions(self, user_id: UUID) -> None:
        """End every session of the user, which revokes its refresh tokens. Raises `UserNotFound`."""
        ...


@dataclass(frozen=True, slots=True)
class Deactivation:
    """What a deactivation did, by tenant, in order."""

    tenants: list[UUID]  # recorded in the audit log of each
    without_admin: list[UUID]  # they have no tenant admin now
    unchecked: list[UUID]  # they lost this admin, and whether they have another could not be found out


async def deactivate_user(
    unit_of_work: UnitOfWork,
    *,
    user_id: UUID,
    actor: Actor,
    directory: MemberDirectory,
    contexts: Callable[[UUID], TenantContext],
) -> Deactivation:
    """Disable the user, end their sessions and record `user.deactivated` in each tenant they are a member of. Never
    refused, not even for a tenant's last tenant admin: the result names such tenants. `contexts` makes the context of
    each tenant: `horizon.core.operator.operator_context` for an operator command. Raises `UserNotFound` or
    `IdentityProviderUnavailable`."""
    organizations = {each.tenant_id: each for each in await directory.organizations_of(user_id) if each.tenant_id}
    tenants = sorted(organizations)
    # Before the account is disabled: the tenant's directory may be letting them back in at this moment, and this waits.
    unsure = [each for each in tenants if not await _not_by_scim(unit_of_work, contexts(each), user_id)]
    await directory.disable_user(user_id)
    await directory.end_sessions(user_id)
    for tenant_id in tenants:
        async with unit_of_work.transaction(contexts(tenant_id)) as connection:
            await disable_member(connection, str(user_id))
            await record(connection, tenant_id, actor, "user.deactivated", target=("user", user_id))
    # And after: it may have been shutting them out at this moment, and have marked it since.
    for tenant_id in tenants:
        await _not_by_scim(unit_of_work, contexts(tenant_id), user_id, wait=True)
    if unsure:
        await directory.disable_user(user_id)
        await directory.end_sessions(user_id)
    done = Deactivation(tenants, without_admin=[], unchecked=[])
    for tenant_id in tenants:  # last: the user is out and it is recorded, whatever happens here
        try:
            async with asyncio.timeout(CHECK_SECONDS):
                if TENANT_ADMIN not in await directory.roles_of(user_id):
                    break
                # Under the lock: a change that still counted on this admin has ended.
                async with unit_of_work.transaction(contexts(tenant_id)) as connection:
                    await lock_admins(connection, tenant_id, idle_seconds=IDLE_SECONDS)
                    if not await has_admin(connection, organizations[tenant_id].id, directory=directory):
                        done.without_admin.append(tenant_id)
        except (TenancyError, IdentityProviderRefused, DBAPIError, TimeoutError):
            logger.exception("tenant admins not checked", extra={"tenant_id": str(tenant_id)})
            done.unchecked.append(tenant_id)
    return done


async def _not_by_scim(unit_of_work: UnitOfWork, context: TenantContext, user_id: UUID, *, wait: bool = False) -> bool:
    """Keep the tenant's directory from letting the user back in over SCIM (`scim_access`); `wait` for a change of the
    user that is being made. `False` when that failed: it never stands in the way of a deactivation."""
    try:
        async with unit_of_work.transaction(context) as connection:
            if wait:
                await lock_user(connection, user_id, idle_seconds=IDLE_SECONDS)
            await clear_marks(connection, [str(user_id)])
    except Exception:
        logger.exception(
            "SCIM may let a deactivated user back in: run deactivate-user again",
            extra={"tenant_id": str(context.tenant_id), "user_id": str(user_id)},
        )
        return False
    return True


async def remove_member(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    *,
    user_id: UUID,
    actor: Actor,
    directory: MemberDirectory,
    change_id: UUID | None = None,
    check: Callable[[AsyncConnection], Awaitable[None]] | None = None,
) -> bool:
    """Remove the user from the context's tenant, end their sessions and record `member.removed` there. `False`
    when they were not a member (the sessions end all the same). Raises `TenantNotFound` when no organization names
    the tenant, `ManagedMember`, `LastTenantAdmin`, `UserNotFound`, `OrganizationConflict` or
    `IdentityProviderUnavailable`. `change_id` names the change a tenant admin asked for, and `check` raises when what
    it was decided from no longer holds: it runs under the lock on the user."""
    organization = await directory.organization_of_tenant(context.tenant_id)
    if organization is None:
        raise TenantNotFound("no organization names this tenant")
    async with unit_of_work.transaction(context) as connection:
        await lock_user(connection, user_id, idle_seconds=IDLE_SECONDS)
        if check is not None:
            await check(connection)
        await keep_an_admin(
            connection, context, organization.id, user_id, directory=directory, idle_seconds=IDLE_SECONDS
        )
        try:
            async with asyncio.timeout(CHANGE_SECONDS):
                removed = await directory.remove_member(organization.id, user_id)
                await directory.end_sessions(user_id)
        except TimeoutError as error:  # a call given up may still take effect, after the locks are gone
            logger.exception(
                "a member may have been removed without its event: run remove-member again",
                extra={"tenant_id": str(context.tenant_id), "user_id": str(user_id)},
            )
            raise IdentityProviderUnavailable("the identity provider took too long") from error
        details = {"membership": "removed" if removed else "absent"}
        await delete_member(connection, str(user_id))
        await record(
            connection,
            context.tenant_id,
            actor,
            "member.removed",
            target=("user", user_id),
            details=details if change_id is None else {**details, "change_id": str(change_id)},
        )
    return removed
