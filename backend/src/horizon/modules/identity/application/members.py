"""The roles of a tenant's members (08 §3), changed by a tenant admin and recorded in the audit log (08 §10).

Roles live in the identity provider, so the change and its event cannot share a transaction. The event is
written first, in a transaction kept open while the roles change; if the change fails, the event rolls back,
and if the commit fails after the change, the roles are put back. Either way the log never misses a change
that stayed and never holds one that did not.
"""

from __future__ import annotations

from typing import Protocol
from uuid import UUID

from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.identity.domain.errors import MemberNotFound, RolesShared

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
    before = await directory.roles_of(user_id)
    if before == roles:
        return roles
    added, removed = roles - before, before - roles
    changed = False
    try:
        async with unit_of_work.transaction(context) as connection:
            await record(
                connection,
                context.tenant_id,
                actor,
                ROLES_CHANGED,
                target=("member", user_id),
                details={"roles_before": ",".join(sorted(before)), "roles_after": ",".join(sorted(roles))},
            )
            if added:
                await directory.grant(user_id, added)
            changed = True
            if removed:
                await directory.revoke(user_id, removed)
    except BaseException:
        if changed:
            await _restore(directory, user_id, before)
        raise
    return roles


async def _restore(directory: RoleDirectory, user_id: UUID, before: frozenset[str]) -> None:
    """Put the roles back as they were, whatever part of the change was made."""
    current = await directory.roles_of(user_id)
    if current - before:
        await directory.revoke(user_id, current - before)
    if before - current:
        await directory.grant(user_id, before - current)
