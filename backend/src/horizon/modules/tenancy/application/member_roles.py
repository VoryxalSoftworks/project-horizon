"""Changing the roles of a tenant's member, recorded in the tenant's audit log (08-multi-tenancy-and-security §3, §10).

Roles live in the identity provider, so the change and its event cannot share a transaction. The event is written
in a transaction kept open while the roles change, under a lock on the user. When the change fails, the roles are put
back before the lock is released, and the event rolls back. Both have a time limit, well under the time the server
lets the transaction sit idle, so the lock outlives them.

A change can still stay without its event: the identity provider is down when the roles are put back, or finishes a
call after it timed out; the commit fails, when its outcome may be unknown, so nothing is put back; or the process is
killed. All but the last are logged, and the realm's admin events hold every change. The same command
completes it: every call that succeeds ends the sessions and records the event, also when the member already held
the roles.

Every session of the user ends with the change: a user who becomes a tenant admin signs in again, with the second
factor the realm asks of one, and no refresh token carries the old roles on. Access tokens already issued keep them
for at most 5 minutes (08 §2).

A change never takes `tenant-admin` from the tenant's last admin (`tenant_admins`).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.permissions import ROLES, TENANT_ADMIN
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.tenancy.application.tenant_admins import CHECK_SECONDS, AdminDirectory, keep_an_admin
from horizon.modules.tenancy.domain.errors import (
    IdentityProviderUnavailable,
    MemberNotFound,
    RolesFromProvider,
    RolesShared,
)
from horizon.modules.tenancy.infrastructure.member_lock import lock_admins, lock_user
from horizon.modules.tenancy.infrastructure.members_table import write_granted_roles
from horizon.modules.tenancy.infrastructure.sso_table import groups_decide

logger = logging.getLogger("horizon.tenancy")

CHANGE_SECONDS = 20  # the most the identity provider may take to change the roles, and again to put them back
IDLE_SECONDS = CHECK_SECONDS + 3 * CHANGE_SECONDS  # so the server never ends the transaction, and its lock, in between


class RoleDirectory(AdminDirectory, Protocol):
    """The identity provider's users and their roles of the API."""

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
    end_sessions: bool = True,
    change_id: UUID | None = None,
    check: Callable[[AsyncConnection], Awaitable[None]] | None = None,
) -> bool:
    """Give the tenant's member exactly `roles`, end their sessions and record `member.roles_changed` with the roles
    before and after. `False` when they already held exactly these (the rest happens all the same). Raises
    `MemberNotFound` for a user outside the tenant, `RolesShared` for a user of several organizations,
    `RolesFromProvider` for one whose roles are their provider's groups',
    `LastTenantAdmin`, `UserNotFound` or `IdentityProviderUnavailable`.

    `end_sessions` is false only for an invited member who accepts: they held no role, so no token carries an old one,
    and they have just signed in with their second factor. `change_id` names the change a tenant admin asked for, and
    `check` raises when what it was decided from no longer holds: it runs under the lock on the user."""
    if not roles or roles - ROLES:
        raise ValueError("a member's roles are one or more roles of the permission matrix")
    committing = False
    try:
        async with unit_of_work.transaction(context) as connection:
            await lock_user(connection, user_id, idle_seconds=IDLE_SECONDS)
            # Under the lock: whoever moves the user to another tenant holds it too, so these roles never follow them.
            organizations = await directory.organizations_of(user_id)
            if context.tenant_id not in {each.tenant_id for each in organizations}:
                raise MemberNotFound("the user is not a member of this tenant")
            if len(organizations) > 1:
                raise RolesShared("the user belongs to several organizations; their roles would change in all of them")
            if check is not None:
                await check(connection)
            if await groups_decide(connection) and await directory.is_federated(user_id):
                raise RolesFromProvider("the groups of the tenant's identity provider decide this member's roles")
            before = await directory.roles_of(user_id)
            if TENANT_ADMIN in before - roles:
                await keep_an_admin(
                    connection,
                    context,
                    organizations[0].id,
                    user_id,
                    directory=directory,
                    idle_seconds=IDLE_SECONDS,
                )
            elif TENANT_ADMIN in roles - before:  # until it commits this may be undone, so nobody counts on it yet
                await lock_admins(connection, context.tenant_id, idle_seconds=IDLE_SECONDS)
            await write_granted_roles(connection, str(user_id), roles)
            details = {"roles_before": ",".join(sorted(before)), "roles_after": ",".join(sorted(roles))}
            await record(
                connection,
                context.tenant_id,
                actor,
                "member.roles_changed",
                target=("user", user_id),
                details=details if change_id is None else {**details, "change_id": str(change_id)},
            )
            try:
                async with asyncio.timeout(CHANGE_SECONDS):
                    await _apply(directory, user_id, before, roles)
                    if end_sessions:
                        await directory.end_sessions(user_id)
            except BaseException as error:
                await _restore(directory, context, user_id, before)  # still under the lock
                if isinstance(error, TimeoutError):  # a call given up may still take effect
                    _log_difference(context, user_id)
                    raise IdentityProviderUnavailable("the identity provider took too long") from error
                raise
            committing = True
    except BaseException:
        if committing:
            _log_difference(context, user_id)
        raise
    return before != roles


async def _apply(directory: RoleDirectory, user_id: UUID, current: frozenset[str], roles: frozenset[str]) -> None:
    if roles - current:
        await directory.grant_roles(user_id, roles - current)
    if current - roles:
        await directory.revoke_roles(user_id, current - roles)


async def _restore(directory: RoleDirectory, context: TenantContext, user_id: UUID, before: frozenset[str]) -> None:
    """Put the roles back, whatever part of the change was made. When that fails too, say so and let the change's own
    error stand."""
    try:
        async with asyncio.timeout(CHANGE_SECONDS):
            await _apply(directory, user_id, await directory.roles_of(user_id), before)
    except Exception:
        _log_difference(context, user_id)


def _log_difference(context: TenantContext, user_id: UUID) -> None:
    logger.exception(
        "member roles may differ from the audit log: run set-member-roles again",
        extra={"tenant_id": str(context.tenant_id), "user_id": str(user_id)},
    )
