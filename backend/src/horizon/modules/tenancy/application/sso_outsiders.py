"""Accounts that a tenant's provider made for addresses outside the tenant's domains (issue #37, ADR-0032).

Keycloak has no filter for SAML. It makes the account, and no member of the organization: its token names no tenant, so
the API refuses it. But it holds an address that is somebody else's. Those accounts are deleted once a day, after the
comparison of members, and when an invitation of the tenant meets one (`member_changes`)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.tenancy.application.member_changes import OUTSIDER_DELETED, MembersDirectory, opens_nothing
from horizon.modules.tenancy.domain.errors import UserNotFound
from horizon.modules.tenancy.domain.sso import DomainState
from horizon.modules.tenancy.infrastructure import sso_table
from horizon.modules.tenancy.infrastructure.member_lock import lock_sso, lock_user

SETTLED = timedelta(minutes=10)  # a first sign-in makes the account a moment before the membership
AT_MOST = 500  # deleted in one day's run; the rest goes the next days
_IDLE_SECONDS = 60


@dataclass(frozen=True, slots=True)
class FederatedAccount:
    id: UUID
    email: str | None
    created_at: datetime

    def is_of(self, domain: str) -> bool:
        return self.email is not None and self.email.lower().endswith(f"@{domain}")


class OutsiderDirectory(MembersDirectory, Protocol):
    async def came_through(self, alias: str, *, at_most: int | None = None) -> list[FederatedAccount]:
        """The accounts that sign in through the identity provider of this alias."""
        ...

    async def set_domains(self, organization_id: str, names: frozenset[str]) -> None:
        """Make these the organization's domains. Raises `SsoDomainTaken` when another organization has one."""
        ...

    async def limit_to(self, alias: str, names: frozenset[str]) -> None:
        """Accept only these domains from now on. With none, the connection is off."""
        ...


async def proven_domains(connection: AsyncConnection) -> frozenset[str]:
    return frozenset(each.name for each in await sso_table.all_domains(connection) if each.state is DomainState.PROVEN)


async def settle_domains(unit_of_work: UnitOfWork, context: TenantContext, *, directory: OutsiderDirectory) -> None:
    """Make Keycloak's domains of the tenant the proven ones again, once a day: a change that no attempt completed can
    have left one there. A tenant that never named a domain is left alone."""
    async with unit_of_work.transaction(context) as connection:
        await lock_sso(connection, context.tenant_id, idle_seconds=_IDLE_SECONDS)
        if not await sso_table.all_domains(connection) and await sso_table.get_connection(connection) is None:
            return
        organization = await directory.organization_of_tenant(context.tenant_id)
        if organization is None:
            return
        names = await proven_domains(connection)
        await directory.limit_to(organization.alias, names)
        await directory.set_domains(organization.id, names)


async def delete_outsiders(
    unit_of_work: UnitOfWork, context: TenantContext, *, actor: Actor, directory: OutsiderDirectory
) -> int:
    """Delete them, with an event for each, and return how many. Only accounts of the tenant's own connection that
    are in no organization at all, and has no password or second factor of its own."""
    async with unit_of_work.transaction(context) as connection:
        if await sso_table.get_connection(connection) is None:
            return 0
    organization = await directory.organization_of_tenant(context.tenant_id)
    if organization is None:
        return 0
    members = {each.id for each in await directory.members_of(organization.id)}
    before = datetime.now(UTC) - SETTLED
    accounts = await directory.came_through(organization.alias)
    outside = [each.id for each in accounts if each.id not in members and each.created_at < before]
    deleted = 0
    for user_id in outside[:AT_MOST]:
        async with unit_of_work.transaction(context) as connection:
            await lock_user(connection, user_id, idle_seconds=_IDLE_SECONDS)
            try:
                if not await opens_nothing(directory, user_id):
                    continue
            except UserNotFound:
                continue
            await record(connection, context.tenant_id, actor, OUTSIDER_DELETED, target=("user", user_id))
            await directory.delete_account(user_id)
        deleted += 1
    return deleted
