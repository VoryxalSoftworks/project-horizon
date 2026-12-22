"""Changing the roles of a tenant's member, recorded in the tenant's audit log (08-multi-tenancy-and-security §3, §10).

Roles live in the identity provider, so the change and its event cannot share a transaction. The event is written
in a transaction kept open while the roles change, under a lock on the user. When the change fails, the roles are put
back before the lock is released and the event rolls back. When the commit fails, the roles are put back unless
someone changed them since.

What cannot be put back (the identity provider is down, the process is killed) is a change without its event. It is
logged, the realm's admin events hold it, and the same command completes it: every call that succeeds ends the
sessions and records the event, also when the member already held the roles.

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
    before and after. `False` when they already held exactly these (the rest happens all the same). Raises
    `MemberNotFound` for a user outside the tenant, `RolesShared` for a user of several organizations, `UserNotFound`
    or `IdentityProviderUnavailable`."""
    if not roles or roles - ROLES:
        raise ValueError("a member's roles are one or more roles of the permission matrix")
    organizations = await directory.organizations_of(user_id)
    if context.tenant_id not in {each.tenant_id for each in organizations}:
        raise MemberNotFound("the user is not a member of this tenant")
    if len(organizations) > 1:
        raise RolesShared("the user belongs to several organizations; their roles would change in all of them")
    before: frozenset[str] | None = None
    changed = False  # the identity provider holds the whole change; only the commit is left
    try:
        async with unit_of_work.transaction(context) as connection:
            await lock_user(connection, user_id)
            before = await directory.roles_of(user_id)
            await record(
                connection,
                context.tenant_id,
                actor,
                "member.roles_changed",
                target=("user", user_id),
                details={"roles_before": ",".join(sorted(before)), "roles_after": ",".join(sorted(roles))},
            )
            try:
                await _apply(directory, user_id, before, roles)
                await directory.end_sessions(user_id)
            except BaseException:
                await _restore(directory, context, user_id, before)  # still under the lock
                raise
            changed = True
    except BaseException:
        if changed and before is not None:  # the lock is gone, so only what this call set is put back
            await _restore(directory, context, user_id, before, only_from=roles)
        raise
    return before != roles


async def _apply(directory: RoleDirectory, user_id: UUID, current: frozenset[str], roles: frozenset[str]) -> None:
    if roles - current:
        await directory.grant_roles(user_id, roles - current)
    if current - roles:
        await directory.revoke_roles(user_id, current - roles)


async def _restore(
    directory: RoleDirectory,
    context: TenantContext,
    user_id: UUID,
    before: frozenset[str],
    *,
    only_from: frozenset[str] | None = None,
) -> None:
    """Put the roles back, whatever part of the change was made; with `only_from`, only when the user holds exactly
    those. When that fails too, say so and let the change's own error stand: the identity provider may then hold roles
    the audit log does not."""
    try:
        current = await directory.roles_of(user_id)
        if only_from is None or current == only_from:
            await _apply(directory, user_id, current, before)
    except Exception:
        logger.exception(
            "member roles may differ from the audit log: run set-member-roles again",
            extra={"tenant_id": str(context.tenant_id), "user_id": str(user_id)},
        )
