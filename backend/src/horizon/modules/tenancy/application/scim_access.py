"""Ending and giving back access as a tenant's directory says over SCIM: the identity worker's side (issue #134,
ADR-0033).

The worker's credential reaches every user of the realm, so whom it touches is decided here and not by the request. An
account is somebody's of the directory only when Keycloak says that it is a member of the tenant of the verified grant.
An address whose account is elsewhere is left alone, and nothing that the tenant can read says so.

- **Out:** the account is disabled and its sessions end, whether the person signs in through the tenant's provider or
  with a Horizon password. A member of another tenant too is only removed from this one. The tenant's last admin stays
  (`tenant_admins`): that is recorded, the person reads as active, and the daily look (`look_again`) tries again.
- **Back:** only somebody whom SCIM shut out. `shut_out` on the row says so. It is written before the account is
  disabled, and whoever shuts the account out for another reason clears it (`revocation`, `sso_changes`). While a row
  is being made its lock is held, so clearing the mark waits for it.

Every step can be repeated: a row stays `due` until its change is made and recorded. Changes to one user run one at a
time under the lock on the user that invitations, role changes and removals take."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from itertools import batched
from typing import Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.tenancy.application.organizations import Account, Organization
from horizon.modules.tenancy.application.revocation import (
    CHANGE_SECONDS,
    IDLE_SECONDS,
    MemberDirectory,
    remove_member,
)
from horizon.modules.tenancy.application.sso_outsiders import proven_domains
from horizon.modules.tenancy.application.tenant_admins import keep_an_admin
from horizon.modules.tenancy.domain.errors import (
    IdentityProviderUnavailable,
    LastTenantAdmin,
    ManagedMember,
    TenantNotFound,
    UserNotFound,
)
from horizon.modules.tenancy.infrastructure import scim_table
from horizon.modules.tenancy.infrastructure.member_lock import lock_user
from horizon.modules.tenancy.infrastructure.members_table import disable_member
from horizon.modules.tenancy.infrastructure.scim_table import Entry

BATCH = 200  # people in one run of the activity
AT_ONCE = 4  # each holds a connection of the worker's pool while Keycloak answers
DEACTIVATED, REACTIVATED, REFUSED = "member.deactivated", "member.reactivated", "member.deactivation_refused"

logger = logging.getLogger("horizon.tenancy")


class ScimDirectory(MemberDirectory, Protocol):
    """The identity provider's users, as ending and giving back their access needs them."""

    async def find_account(self, email: str) -> Account | None:
        """The user with exactly this address."""
        ...

    async def enable_user(self, user_id: UUID) -> None:
        """The user can sign in again. Raises `UserNotFound`."""
        ...


@dataclass(frozen=True, slots=True)
class _Found:
    """A person's account, checked under the lock on the user."""

    id: UUID
    enabled: bool
    elsewhere: bool  # a member of another tenant too


async def apply_changes(
    unit_of_work: UnitOfWork, context: TenantContext, *, actor: Actor, directory: ScimDirectory
) -> bool:
    """Make the next changes of the tenant's people, at most `BATCH`. Whether more are left. One that fails does not
    stop the others: its error is raised after them, and a retry makes the rest."""
    organization = await directory.organization_of_tenant(context.tenant_id)
    if organization is None:
        raise TenantNotFound("no organization names this tenant")
    if not organization.enabled:
        return False  # the tenant is closed (ADR-0026): nobody of it signs in
    async with unit_of_work.transaction(context) as connection:
        entries = await scim_table.due_entries(connection, BATCH)
    changes = _Changes(unit_of_work, context, organization, actor, directory)
    # First whose account an address was that was given up: somebody else has it now, and may be on their way out.
    failed = await changes.make([each for each in entries if each.former_address is not None])
    failed = await changes.make([each for each in entries if each.former_address is None]) or failed
    if failed is not None:
        raise failed
    async with unit_of_work.transaction(context) as connection:
        return await scim_table.anything_due(connection)  # also what changed while it was being made


async def look_again(
    unit_of_work: UnitOfWork, context: TenantContext, *, actor: Actor, directory: ScimDirectory
) -> int:
    """Once a day: shut out everybody inactive who has access all the same, and return how many were looked at. Their
    account was made since, a tenant admin was the last one, or somebody enabled it by hand."""
    async with unit_of_work.transaction(context) as connection:
        if not await scim_table.anybody_inactive(connection):
            return 0
    organization = await directory.organization_of_tenant(context.tenant_id)
    if organization is None or not organization.enabled:
        return 0
    enabled = [each for each in await directory.members_of(organization.id) if each.enabled]
    async with unit_of_work.transaction(context) as connection:
        found = await scim_table.make_due_again(
            connection,
            accounts=[str(each.id) for each in enabled],
            addresses=[each.email.lower() for each in enabled if each.email is not None],
        )
        waiting = await scim_table.anything_due(connection)
    while waiting:
        waiting = await apply_changes(unit_of_work, context, actor=actor, directory=directory)
    return found


@dataclass(frozen=True, slots=True)
class _Changes:
    unit_of_work: UnitOfWork
    context: TenantContext
    organization: Organization
    actor: Actor
    directory: ScimDirectory

    async def make(self, entries: Sequence[Entry]) -> BaseException | None:
        """Make each, whatever becomes of the others, and return the first failure."""
        failed: BaseException | None = None
        for some in batched(entries, AT_ONCE):
            for result in await asyncio.gather(*map(self._one, some), return_exceptions=True):
                if isinstance(result, BaseException):
                    failed = failed or result
        return failed

    async def _one(self, entry: Entry) -> None:
        try:
            async with asyncio.timeout(CHANGE_SECONDS):
                account = await self._account_of(entry)
            if entry.former_address is not None:
                await self._link(entry, account)
            elif account is None:
                await self._nobody(entry)
            elif entry.active:
                await self._let_in(entry, account)
            else:
                await self._shut_out(entry, account)
        except TimeoutError as error:
            raise IdentityProviderUnavailable("the identity provider took too long") from error

    # ---- whose account it is ------------------------------------------------------------------------------- #

    async def _account_of(self, entry: Entry) -> UUID | None:
        """The account the person signs in with, as far as it is known before the lock."""
        if entry.account_id is not None:
            return UUID(entry.account_id)
        async with self.unit_of_work.transaction(self.context) as connection:
            domains = await proven_domains(connection)
            asked = [entry.former_address or entry.address]
            if asked[0] is not None and await scim_table.address_was_anothers(connection, asked[0], entry.id):
                raise IdentityProviderUnavailable("whose account the address is must be found out first")
            # Somebody whose user name is an address too may sign in with that one.
            name = (entry.user_name or "").lower()
            if (
                "@" in name
                and name not in asked
                and not await scim_table.address_is_anothers(connection, name, entry.id)
            ):
                asked.append(name)
        for address in asked:
            if address is None or address.rpartition("@")[2] not in domains:
                continue  # the company does not own it (any more): it may be anybody's
            account = await self.directory.find_account(address)
            if account is not None:
                return account.id
        return None

    async def _check(self, connection: AsyncConnection, entry: Entry, account_id: UUID) -> _Found | None:
        """The account, if it is this tenant's member and nobody else's of the directory. Under the lock on the user."""
        try:
            organizations = {each.id for each in await self.directory.organizations_of(account_id)}
            account = await self.directory.get_account(account_id)
        except UserNotFound:
            return None
        if self.organization.id not in organizations:
            return None
        other = await scim_table.entry_of_account(connection, str(account_id))
        if other is not None and other.id != entry.id and not other.deleted:
            return None  # they had this address before, and somebody else has it now
        return _Found(account_id, account.enabled, elsewhere=len(organizations) > 1)

    @asynccontextmanager
    async def _locked(self, account_id: UUID) -> AsyncIterator[AsyncConnection]:
        async with self.unit_of_work.transaction(self.context) as connection:
            await lock_user(connection, account_id, idle_seconds=IDLE_SECONDS)
            async with asyncio.timeout(CHANGE_SECONDS):
                yield connection

    async def _link(self, entry: Entry, account_id: UUID | None) -> None:
        """Somebody moved to another address before their account was known: it is the one of the earlier address. The
        row stays due, for what else changed."""
        if account_id is None:
            async with self.unit_of_work.transaction(self.context) as connection:
                await scim_table.write_entry(connection, entry, former_address=None)
            return
        async with self._locked(account_id) as connection:
            found = await self._check(connection, entry, account_id)
            linked = {}
            if found is not None:
                await self._take_over(connection, entry, found)
                linked = {"account_id": str(found.id)}
            await scim_table.write_entry(connection, entry, former_address=None, **linked)

    async def _nobody(self, entry: Entry) -> None:
        """There is no account of the tenant's: the person never signed in, or it is gone."""
        async with self.unit_of_work.transaction(self.context) as connection:
            if entry.deleted:
                await scim_table.drop_entry(connection, entry.id)
            else:
                await scim_table.settle(connection, entry, account_id=None, shut_out=False, refused=None)

    async def _take_over(self, connection: AsyncConnection, entry: Entry, found: _Found) -> bool:
        """Whether SCIM shut the account out, for this person or for the same one before they were deleted, whose row
        goes."""
        now = await scim_table.get_entry(connection, entry.id)
        shut_out = now is not None and now.shut_out
        before = await scim_table.entry_of_account(connection, str(found.id))
        if before is not None and before.id != entry.id:
            shut_out = shut_out or before.shut_out
            await scim_table.drop_entry(connection, before.id)
            if before.shut_out:  # the mark goes with the account
                await scim_table.write_entry(connection, entry, account_id=str(found.id), shut_out=True)
        return shut_out

    # ---- out --------------------------------------------------------------------------------------------------- #

    async def _shut_out(self, entry: Entry, account_id: UUID) -> None:
        async with self._locked(account_id) as connection:  # the mark first, in a transaction of its own
            found = await self._check(connection, entry, account_id)
            if found is not None:
                await self._take_over(connection, entry, found)
                mark = {"shut_out": True} if found.enabled and not found.elsewhere else {}
                await scim_table.write_entry(connection, entry, account_id=str(found.id), **mark)
        if found is None:
            await self._nobody(entry)
        elif found.elsewhere:
            await self._leave(entry, account_id)
        else:
            try:
                await self._disable(entry, account_id)
            except LastTenantAdmin as error:
                await self._refused(entry, account_id, error.code)

    async def _disable(self, entry: Entry, account_id: UUID) -> None:
        async with self.unit_of_work.transaction(self.context) as connection:
            await lock_user(connection, account_id, idle_seconds=IDLE_SECONDS)
            await keep_an_admin(
                connection,
                self.context,
                self.organization.id,
                account_id,
                directory=self.directory,
                idle_seconds=IDLE_SECONDS,
            )
            now = await scim_table.get_entry(connection, entry.id)
            if now is None:
                return  # erased meanwhile (`user-delete`)
            await disable_member(connection, str(account_id))
            if now.shut_out:  # else somebody else shut them out, before or meanwhile, and that is recorded there
                await self._record(connection, DEACTIVATED, account_id, entry)
            await scim_table.settle(connection, entry, refused=None, **_forgotten(entry))
            async with asyncio.timeout(CHANGE_SECONDS):
                await self.directory.disable_user(account_id)
                await self.directory.end_sessions(account_id)

    async def _leave(self, entry: Entry, account_id: UUID) -> None:
        """Remove somebody who is another tenant's member too from this one, and from this one only."""
        try:
            await remove_member(
                self.unit_of_work, self.context, user_id=account_id, actor=self.actor, directory=self.directory
            )
        except (LastTenantAdmin, ManagedMember) as error:
            await self._refused(entry, account_id, error.code)
            return
        await self._nobody(entry)

    async def _refused(self, entry: Entry, account_id: UUID, code: str) -> None:
        logger.warning(
            "somebody inactive in the directory keeps their access",
            extra={"tenant_id": str(self.context.tenant_id), "user_id": str(account_id), "code": code},
        )
        async with self.unit_of_work.transaction(self.context) as connection:
            if entry.refused != code:  # once, and not on each day that it is tried again
                await self._record(connection, REFUSED, account_id, entry, code=code)
            await scim_table.settle(
                connection, entry, account_id=str(account_id), shut_out=False, refused=code, **_forgotten(entry)
            )

    # ---- back -------------------------------------------------------------------------------------------------- #

    async def _let_in(self, entry: Entry, account_id: UUID) -> None:
        async with self._locked(account_id) as connection:
            found = await self._check(connection, entry, account_id)
            if found is not None:
                domains = await proven_domains(connection)
                shut_out = await self._take_over(connection, entry, found)
                if shut_out and (entry.address or "").rpartition("@")[2] in domains:
                    roles = await self.directory.roles_of(account_id)
                    federated = await self.directory.is_federated(account_id)
                    await scim_table.list_as_active(connection, str(account_id), roles, federated=federated)
                    await self._record(connection, REACTIVATED, account_id, entry)
                    settled = await scim_table.settle(
                        connection, entry, account_id=str(account_id), shut_out=False, refused=None
                    )
                    if not settled:  # shut out again meanwhile: nobody comes in between, and a retry decides again
                        raise IdentityProviderUnavailable("the person changed while they were let back in")
                    await self.directory.enable_user(account_id)
                else:
                    await scim_table.settle(connection, entry, account_id=str(account_id), refused=None)
        if found is None:
            await self._nobody(entry)

    async def _record(
        self, connection: AsyncConnection, action: str, account_id: UUID, entry: Entry, **details: str
    ) -> None:
        await record(
            connection,
            self.context.tenant_id,
            self.actor,
            action,
            target=("user", account_id),
            details={"scim_user_id": str(entry.id), **details},
        )


def _forgotten(entry: Entry) -> dict[str, object]:
    """Of somebody deleted nothing stays but the account's id, once it is known."""
    return {"address": None} if entry.deleted else {}
