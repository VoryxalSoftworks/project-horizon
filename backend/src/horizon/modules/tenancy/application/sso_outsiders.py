"""Accounts that a tenant's provider made for addresses outside the tenant's domains (issue #37, ADR-0032).

Keycloak has no filter for SAML. It makes the account, and no member of the organization: its token names no tenant, so
the API refuses it. But it holds an address that is somebody else's. Those accounts are deleted once a day, after the
comparison of members, and when an invitation of the tenant meets one (`member_changes`)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol
from uuid import UUID

from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.tenancy.application.member_changes import OUTSIDER_DELETED, MembersDirectory
from horizon.modules.tenancy.domain.errors import UserNotFound
from horizon.modules.tenancy.infrastructure import sso_table
from horizon.modules.tenancy.infrastructure.member_lock import lock_user

SETTLED = timedelta(minutes=10)  # a first sign-in makes the account a moment before the membership
AT_MOST = 500  # deleted in one day's run; the rest goes the next days
_IDLE_SECONDS = 60


@dataclass(frozen=True, slots=True)
class FederatedAccount:
    id: UUID
    created_at: datetime


class OutsiderDirectory(MembersDirectory, Protocol):
    async def came_through(self, alias: str, *, at_most: int | None = None) -> list[FederatedAccount]:
        """The accounts that the identity provider of this alias made."""
        ...


async def delete_outsiders(
    unit_of_work: UnitOfWork, context: TenantContext, *, actor: Actor, directory: OutsiderDirectory
) -> int:
    """Delete them, with an event for each, and return how many. Only accounts of the tenant's own connection that
    are in no organization at all."""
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
                if await directory.organizations_of(user_id):
                    continue
            except UserNotFound:
                continue
            await record(connection, context.tenant_id, actor, OUTSIDER_DELETED, target=("user", user_id))
            await directory.delete_account(user_id)
        deleted += 1
    return deleted
