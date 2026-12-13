"""The roles of a tenant's members (08 §3), changed by a tenant admin and recorded in the audit log (08 §10).

Roles live in the identity provider, so the change and its event cannot share a transaction. The event is
written in a transaction kept open while the roles change: if the change fails, the event rolls back and the
roles are put back; if the commit fails after the change, the roles are put back too. Either way the log never
misses a change that stayed and never holds one that did not. The transaction also holds a lock on the member,
so two changes to one member run one after the other and each event's roles are the ones that were set.

That transaction keeps a database connection for up to three calls to the identity provider: acceptable for a
change only tenant admins make, now and then.
"""

from __future__ import annotations

import logging
from typing import Protocol
from uuid import UUID

from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.identity.domain.errors import MemberNotFound, RolesShared
from horizon.modules.identity.infrastructure.member_lock import lock_member

logger = logging.getLogger("horizon.identity")
ROLES_CHANGED = "member.roles_changed"


class RoleDirectory(Protocol):
    """The users, organizations and roles of the identity provider."""

    async def organizations_of(self, user_id: UUID) -> list[str | None] | None:
        """The tenant id of each organization the user belongs to (None for one without), or None when there is
        no such user."""
        ...

    async def roles_of(self, user_id: UUID) -> frozenset[str]:
        """The user's roles of the API."""
        ...

    async def grant(self, user_id: UUID, roles: frozenset[str]) -> None: ...

    async def revoke(self, user_id: UUID, roles: frozenset[str]) -> None: ...


async def change_roles(
    unit_of_work: UnitOfWork,
    directory: RoleDirectory,
    context: TenantContext,
    user_id: UUID,
    roles: frozenset[str],
    *,
    actor: Actor,
) -> frozenset[str]:
    """Give the tenant's member `user_id` exactly `roles`, and record `member.roles_changed` with the roles
    before and after. `MemberNotFound` for a user outside the tenant, `RolesShared` for a user of several
    organizations. The same roles again change nothing and record nothing."""
    organizations = await directory.organizations_of(user_id)
    if not organizations or str(context.tenant_id) not in organizations:
        raise MemberNotFound("no member of this tenant has this id")
    if len(organizations) > 1:
        raise RolesShared("the user belongs to several organizations; their roles would change in all of them")
    started, before = False, frozenset[str]()
    try:
        async with unit_of_work.transaction(context) as connection:
            await lock_member(connection, context, user_id)
            before = await directory.roles_of(user_id)
            if before == roles:
                return roles
            await record(
                connection,
                context.tenant_id,
                actor,
                ROLES_CHANGED,
                target=("member", user_id),
                details={"roles_before": ",".join(sorted(before)), "roles_after": ",".join(sorted(roles))},
            )
            started = True  # from here on, the identity provider may hold part of the change
            if roles - before:
                await directory.grant(user_id, roles - before)
            if before - roles:
                await directory.revoke(user_id, before - roles)
    except BaseException:
        if started:
            await _restore(directory, context, user_id, before)
        raise
    return roles


async def _restore(directory: RoleDirectory, context: TenantContext, user_id: UUID, before: frozenset[str]) -> None:
    """Put the roles back as they were, whatever part of the change was made. If that fails too, the identity
    provider may hold roles the log does not: say so loudly, and let the change's own error stand."""
    try:
        current = await directory.roles_of(user_id)
        if current - before:
            await directory.revoke(user_id, current - before)
        if before - current:
            await directory.grant(user_id, before - current)
    except Exception:
        logger.exception(
            "member roles may differ from the audit log: restoring them failed",
            extra={"tenant_id": str(context.tenant_id), "user_id": str(user_id)},
        )
