"""What a change of somebody's groups at the tenant's directory does to them: the identity worker's side (issue #591,
ADR-0035).

With pairs of group and role, the groups of the tenant's provider decide every role of the people who come through it,
at every sign-in. SCIM says sooner that somebody left or joined a group, so between two sign-ins:

- **Left:** a role is taken once SCIM has them in no group of the role, and the sessions end. If a pair of the role
  names a group that SCIM never sent, nobody can tell: only the sessions end, and the next sign-in decides.
- **Joined:** the sessions end, unless they hold the role already. The next sign-in gives it.

**No role is ever given here:** `GroupDirectory` has no way to. So whatever is taken by mistake comes back at a
sign-in, and a leaked key gives nobody a right. Somebody with a Horizon password is left alone, the tenant's last admin
with them. So are the roles of a member of another tenant too: the account's roles are both tenants'.

A person is looked at in two transactions, each under the lock on the user that every change of roles takes. The first
writes which roles are being taken and that the sessions end; the second does it, and records it. If it fails half
way, the role is not put back, and the next attempt ends the sessions although the role is gone by then."""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import reduce
from itertools import batched
from typing import Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.tenancy.application.revocation import CHANGE_SECONDS
from horizon.modules.tenancy.application.scim_access import AT_ONCE, Accounts, Found, ScimDirectory
from horizon.modules.tenancy.application.scim_group_requests import mapped_groups
from horizon.modules.tenancy.domain.errors import IdentityProviderUnavailable, TenantNotFound
from horizon.modules.tenancy.domain.scim_groups import Decision, Mapped, decide
from horizon.modules.tenancy.domain.sso import SsoStatus
from horizon.modules.tenancy.infrastructure import scim_groups_table as table
from horizon.modules.tenancy.infrastructure import scim_table, sso_table
from horizon.modules.tenancy.infrastructure.scim_groups_table import GroupChange
from horizon.modules.tenancy.infrastructure.scim_table import Entry

BATCH = 200  # people in one run of the activity
ROLES_CHANGED, SIGNED_OUT = "member.roles_changed", "member.signed_out"


class GroupDirectory(ScimDirectory, Protocol):
    """The identity provider's users, as their groups can change them. It gives no role."""

    async def providers_of(self, user_id: UUID) -> frozenset[str]:
        """The aliases of the tenants' providers that the user signs in through."""
        ...

    async def revoke_roles(self, user_id: UUID, roles: frozenset[str]) -> None: ...


async def apply_group_changes(
    unit_of_work: UnitOfWork, context: TenantContext, *, actor: Actor, directory: GroupDirectory
) -> bool:
    """Look at the next people whose groups changed, at most `BATCH`. Whether more are left. One that fails does not
    stop the others: its error is raised after them. While the pairs are being changed nothing is done: what is
    to be looked at waits until it is known which ones decide."""
    async with unit_of_work.transaction(context) as connection:
        changes = await table.next_changes(connection, BATCH)
        connected = await sso_table.get_connection(connection)
    if not changes or (connected is not None and connected.outcome(datetime.now(UTC))[0] is SsoStatus.RUNNING):
        return False
    organization = await directory.organization_of_tenant(context.tenant_id)
    if organization is None:
        raise TenantNotFound("no organization names this tenant")
    if not organization.enabled:
        return False  # the tenant is closed (ADR-0026): nobody of it signs in
    work = _Work(unit_of_work, context, actor, directory, Accounts(unit_of_work, context, organization, directory))
    failed: BaseException | None = None
    for some in batched(changes, AT_ONCE):
        for result in await asyncio.gather(*map(work.look_at, some), return_exceptions=True):
            if isinstance(result, BaseException):
                failed = failed or result
    if failed is not None:
        raise failed
    async with unit_of_work.transaction(context) as connection:
        return await table.anything_to_change(connection)


async def tidy_groups(unit_of_work: UnitOfWork, context: TenantContext) -> None:
    """Once a day: forget what nothing needs any more."""
    async with unit_of_work.transaction(context) as connection:
        mapped = await mapped_groups(connection)
        await table.tidy(connection, _keys(mapped))


def _keys(mapped: Sequence[Mapped]) -> frozenset[str]:
    """The groups that a pair names."""
    return frozenset().union(*(keys for each in mapped for keys in each.pairs.values()))


@dataclass(frozen=True, slots=True)
class _Work:
    unit_of_work: UnitOfWork
    context: TenantContext
    actor: Actor
    directory: GroupDirectory
    accounts: Accounts

    async def look_at(self, change: GroupChange) -> None:
        try:
            person = await self._person(change)
            if person is not None and person.former_address is not None:
                raise IdentityProviderUnavailable("whose account the earlier address has must be found out first")
            async with asyncio.timeout(CHANGE_SECONDS):
                account = None if person is None else await self.accounts.find(person)
            if person is None or account is None:
                await self._nothing(change)
                return
            begun = await self._begin(change, person, account)
            if begun is not None:
                await self._make(*begun, person, account)
        except TimeoutError as error:
            raise IdentityProviderUnavailable("the identity provider took too long") from error

    async def _person(self, change: GroupChange) -> Entry | None:
        async with self.unit_of_work.transaction(self.context) as connection:
            await table.tried_change(connection, change)
            return await scim_table.get_entry(connection, change.user_id)

    async def _nothing(self, change: GroupChange) -> None:
        async with self.unit_of_work.transaction(self.context) as connection:
            await table.end_change(connection, change)

    async def _begin(self, read: GroupChange, person: Entry, account_id: UUID) -> tuple[GroupChange, Decision] | None:
        """Decide, and write what is about to be made. None when there is nothing to make."""
        async with self.accounts.locked(account_id) as connection:
            # Again, now that nobody else is at it: another attempt may have begun it, or made it, since it was read.
            change = await table.get_change(connection, read.user_id)
            if change is None:
                return None
            found = await self.accounts.check(connection, person, account_id)
            decision = Decision()
            if found is not None and await self._comes_through_it(account_id):
                decision = await self._decide(connection, change, found, left=change.left, joined=change.joined)
            if found is None or not (decision.sign_out or change.signing_out):
                await table.end_change(connection, change)
                return None
            taking = decision.take | change.taking
            if not await table.begin_change(connection, change, taking):
                return None  # more was added meanwhile: the next run decides again
            begun = Decision(taking, sign_out=True, left=decision.left or bool(taking))
            return replace(change, taking=taking), begun

    async def _comes_through_it(self, account_id: UUID) -> bool:
        """Whether the person signs in through this tenant's provider: another one's groups decide nothing here."""
        return self.accounts.organization.alias in await self.directory.providers_of(account_id)

    async def _decide(
        self,
        connection: AsyncConnection,
        change: GroupChange,
        found: Found,
        *,
        left: Collection[str],
        joined: Collection[str] = (),
    ) -> Decision:
        """From what is true now."""
        held = await self.directory.roles_of(found.id)
        mapped = await mapped_groups(connection, sent=True)
        groups = await table.groups_of(connection, change.user_id, _keys(mapped))
        found_by = [decide(each, left=left, joined=joined, groups=groups, held=held) for each in mapped]
        decision = reduce(Decision.and_by, found_by) if found_by else Decision()
        if found.elsewhere:
            return replace(decision, take=frozenset())
        # Somebody shut out has no session, and must not come back with the role.
        return decision if found.enabled else replace(decision, sign_out=bool(decision.take))

    async def _make(self, change: GroupChange, begun: Decision, person: Entry, account_id: UUID) -> None:
        """Take the roles that are to go, end the sessions, and record it."""
        async with self.accounts.locked(account_id) as connection:
            if not await table.is_begun(connection, change.user_id):
                return  # another attempt, which had not ended, made it: they may have signed in again since
            found = await self.accounts.check(connection, person, account_id)
            if found is None:  # they left the tenant meanwhile
                await table.end_change(connection, change)
                return
            decision = Decision()
            if await self._comes_through_it(account_id):
                decision = await self._decide(connection, change, found, left=change.taking)
            held = await self.directory.roles_of(account_id)
            take = decision.take & change.taking
            before = held | change.taking  # an earlier attempt may have taken them, and failed after it
            after = held - take
            await self._record(connection, change, account_id, before, after, left=begun.left)
            if before != after:
                await table.write_roles(connection, str(account_id), after)
            if take:
                await self.directory.revoke_roles(account_id, take)
            await self.directory.end_sessions(account_id)  # last: no session has a token with the role after it
            await table.end_change(connection, change)

    async def _record(
        self,
        connection: AsyncConnection,
        change: GroupChange,
        account_id: UUID,
        before: frozenset[str],
        after: frozenset[str],
        *,
        left: bool,
    ) -> None:
        details = {"scim_user_id": str(change.user_id), "reason": "group_left" if left else "group_joined"}
        if before != after:
            details |= {"roles_before": ",".join(sorted(before)), "roles_after": ",".join(sorted(after))}
        await record(
            connection,
            self.context.tenant_id,
            self.actor,
            SIGNED_OUT if before == after else ROLES_CHANGED,
            target=("user", account_id),
            details=details,
        )
