"""Changing the roles of a tenant's member, recorded in the tenant's audit log (08-multi-tenancy-and-security §3, §10).

Roles live in the identity provider, so the change and its event cannot share a transaction. The event is written
in a transaction kept open while the roles change: when the change or the commit fails, the event rolls back and the
roles are put back. The transaction holds a lock on the user, so the roles an event names are the ones that were set.
Only a process killed between the change and the commit leaves a change without its event; the realm's admin events
still hold it.

Every session of the user ends with the change: a user who becomes a tenant admin signs in again, with the second
factor the realm asks of one, and no refresh token carries the old roles on. Access tokens already issued keep them
for at most 5 minutes (08 §2).
"""

from __future__ import annotations

import logging
from typing import Protocol
from uuid import UUID

from horizon.core.permissions import ROLES
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.tenancy.application.organizations import Organization
from horizon.modules.tenancy.domain.errors import MemberNotFound, RolesShared
from horizon.modules.tenancy.infrastructure.member_lock import lock_user

logger = logging.getLogger("horizon.tenancy")


class RoleDirectory(Protocol):
    """The identity provider's users and their roles of the API."""

    async def organizations_of(self, user_id: UUID) -> list[Organization]:
        """The organizations the user is a member of. Raises `UserNotFound`."""
        ...

    async def roles_of(self, user_id: UUID) -> frozenset[str]:
        """The user's roles of the API."""
        ...

    async def grant_roles(self, user_id: UUID, roles: frozenset[str]) -> None: ...

    async def revoke_roles(self, user_id: UUID, roles: frozenset[str]) -> None: ...

    async def end_sessions(self, user_id: UUID) -> None:
        """End every session of the user, which revokes its refresh tokens. Raises `UserNotFound`."""
        ...


async def set_member_roles(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    *,
    user_id: UUID,
    roles: frozenset[str],
    actor: Actor,
    directory: RoleDirectory,
) -> bool:
    """Give the tenant's member exactly `roles`, end their sessions and record `member.roles_changed` with the roles
    before and after. `False` when they already held exactly these: nothing changes and nothing is recorded.
    Raises `MemberNotFound` for a user outside the tenant, `RolesShared` for a user of several organizations,
    `UserNotFound` or `IdentityProviderUnavailable`."""
    if not roles or roles - ROLES:
        raise ValueError("a member's roles are one or more roles of the permission matrix")
    organizations = await directory.organizations_of(user_id)
    if context.tenant_id not in {each.tenant_id for each in organizations}:
        raise MemberNotFound("the user is not a member of this tenant")
    if len(organizations) > 1:
        raise RolesShared("the user belongs to several organizations; their roles would change in all of them")
    started, before = False, frozenset[str]()
    try:
        async with unit_of_work.transaction(context) as connection:
            await lock_user(connection, user_id)
            before = await directory.roles_of(user_id)
            if before == roles:
                return False
            await record(
                connection,
                context.tenant_id,
                actor,
                "member.roles_changed",
                target=("user", user_id),
                details={"roles_before": ",".join(sorted(before)), "roles_after": ",".join(sorted(roles))},
            )
            started = True  # from here on, the identity provider may hold part of the change
            if roles - before:
                await directory.grant_roles(user_id, roles - before)
            if before - roles:
                await directory.revoke_roles(user_id, before - roles)
            await directory.end_sessions(user_id)
    except BaseException:
        if started:
            await _restore(directory, context, user_id, before)
        raise
    return True


async def _restore(directory: RoleDirectory, context: TenantContext, user_id: UUID, before: frozenset[str]) -> None:
    """Put the roles back, whatever part of the change was made. When that fails too, say so and let the change's own
    error stand: the identity provider may then hold roles the audit log does not."""
    try:
        current = await directory.roles_of(user_id)
        if current - before:
            await directory.revoke_roles(user_id, current - before)
        if before - current:
            await directory.grant_roles(user_id, before - current)
    except Exception:
        logger.exception(
            "member roles may differ from the audit log: restoring them failed",
            extra={"tenant_id": str(context.tenant_id), "user_id": str(user_id)},
        )
