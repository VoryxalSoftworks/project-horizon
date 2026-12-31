"""Ending and giving back access as a tenant's directory says over SCIM: the identity worker's side (issue #134,
ADR-0033).

The worker's credential reaches every user of the realm, so whom it touches is decided here and not by the request. An
account is somebody's of the directory only when Keycloak says that it is a member of the tenant of the verified grant.
An address whose account is elsewhere is left alone, and nothing that the tenant can read says so.

- **Out:** the account is disabled and its sessions end, whether the person signs in through the tenant's provider or
  with a Horizon password. A member of another tenant too is only removed from this one. The tenant's last admin stays
  (`tenant_admins`): that is recorded, the person reads as active, and the daily look (`look_again`) tries again.
- **Back:** only somebody whom SCIM shut out. `shut_out` on the row says so. It is written before the account is
  disabled, and whoever shuts the account out for another reason clears it (`revocation`, `sso_changes`).
- **Whose account:** the one with the person's address. Somebody deleted at the directory and added again is the same
  person only with the same `externalId`: a new employee who gets an old address never gets the old account.

Every step can be repeated: a row stays `due` until its change is made and recorded. Two runs of one tenant can meet,
since the daily look is not the workflow's. Each transaction therefore takes the lock on the user that invitations, role
changes and removals take, asks Keycloak again, and locks the row: if that changed since it was read, or another run
made it, nothing is done (`_Stale`). What the row has now is then made by whoever finds it due. A row is locked before
the tenant's admins are, against the order of `member_lock`: nobody who holds that lock wants another's row."""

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
AGAIN_AT_MOST = 500  # looked at again in one day's run; the rest goes the next days
AT_ONCE = 3  # each holds a connection of the worker's pool while Keycloak answers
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
class Found:
    """A person's account, checked under the lock on the user."""

    id: UUID
    enabled: bool
    elsewhere: bool  # a member of another tenant too
    before: Entry | None  # the same person's row from before they were deleted at the directory


class _Stale(Exception):
    """The person changed since the row was read, or another run made their change."""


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
    changes = _changes(unit_of_work, context, organization, actor, directory)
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
    account was made since, a tenant admin was the last one, or somebody enabled it by hand. Whoever lost their access
    in another way meanwhile, removed or deactivated by hand, is no longer one who could not be shut out."""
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
            limit=AGAIN_AT_MOST,
        )
        await scim_table.clear_refusals(connection, but=[str(each.id) for each in enabled])
    failed = await _changes(unit_of_work, context, organization, actor, directory).make(found)
    if failed is not None:
        raise failed
    return len(found)


@dataclass(frozen=True, slots=True)
class Accounts:
    """Whose account it is that somebody of the tenant's directory has, for their access and for their groups."""

    unit_of_work: UnitOfWork
    context: TenantContext
    organization: Organization
    directory: ScimDirectory

    async def find(self, entry: Entry) -> UUID | None:
        """The account the person signs in with, as far as it is known before the lock."""
        if entry.account_id is not None:
            return UUID(entry.account_id)
        named = [entry.former_address or entry.address]
        async with self.unit_of_work.transaction(self.context) as connection:
            # Somebody whose user name is an address too may sign in with that one.
            name = (entry.user_name or "").lower()
            if "@" in name and not await scim_table.address_is_anothers(connection, name, entry.id):
                named.append(name)
            domains = await proven_domains(connection)
            # Out of a proven domain, the company does not own it (any more): it may be anybody's.
            asked = [each for each in named if each is not None and each.rpartition("@")[2] in domains]
            for address in asked:
                if await scim_table.address_was_anothers(connection, address, entry):
                    raise IdentityProviderUnavailable("whose account the address is must be found out first")
        for address in asked:
            account = await self.directory.find_account(address)
            if account is not None:
                return account.id
        return None

    async def check(self, connection: AsyncConnection, entry: Entry, account_id: UUID) -> Found | None:
        """The account, if it is this tenant's member and this person's. Under the lock on the user."""
        try:
            organizations = {each.id for each in await self.directory.organizations_of(account_id)}
            account = await self.directory.get_account(account_id)
        except UserNotFound:
            return None
        if self.organization.id not in organizations:
            return None
        owner = await scim_table.lock_entry_of_account(connection, str(account_id))
        before = None if owner is None or owner.id == entry.id else owner
        if before is not None:
            same = entry.external_digest is not None and entry.external_digest == before.external_digest
            if not before.deleted or not same:
                return None  # somebody who had the address before
        return Found(account_id, account.enabled, elsewhere=len(organizations) > 1, before=before)

    @asynccontextmanager
    async def locked(self, account_id: UUID) -> AsyncIterator[AsyncConnection]:
        async with self.unit_of_work.transaction(self.context) as connection:
            await lock_user(connection, account_id, idle_seconds=IDLE_SECONDS)
            async with asyncio.timeout(CHANGE_SECONDS):
                yield connection


@dataclass(frozen=True, slots=True)
class _Changes:
    unit_of_work: UnitOfWork
    context: TenantContext
    organization: Organization
    actor: Actor
    directory: ScimDirectory
    accounts: Accounts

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
                account = await self.accounts.find(entry)
            if entry.former_address is not None:
                await self._link(entry, account)
            elif account is None:
                await self._nobody(entry)
            elif entry.active:
                await self._let_in(entry, account)
            else:
                await self._shut_out(entry, account)
        except _Stale:
            return
        except TimeoutError as error:
            raise IdentityProviderUnavailable("the identity provider took too long") from error

    # ---- the row ------------------------------------------------------------------------------------------------ #

    async def _row(self, connection: AsyncConnection, entry: Entry) -> Entry:
        row = await scim_table.lock_entry(connection, entry)
        if row is None:
            raise _Stale
        return row

    async def _take_over(
        self, connection: AsyncConnection, row: Entry, found: Found, *, shutting_out: bool = False
    ) -> bool:
        """Write whose account it is, and that SCIM shuts it out. The row from before they were deleted goes, and its
        mark comes along. Whether SCIM had shut the account out."""
        shut_out = row.shut_out
        if found.before is not None:
            shut_out = shut_out or found.before.shut_out
            await scim_table.drop_entry(connection, found.before.id)
        await scim_table.write_entry(
            connection, row, done=False, account_id=str(found.id), shut_out=shut_out or shutting_out
        )
        return shut_out

    async def _link(self, entry: Entry, account_id: UUID | None) -> None:
        """Somebody moved to another address before their account was known: it is the one of the earlier address. The
        row stays due, for what else changed."""
        found = None
        if account_id is None:
            async with self.unit_of_work.transaction(self.context) as connection:
                await self._linked(connection, entry, found)
            return
        async with self.accounts.locked(account_id) as connection:
            await self._linked(connection, entry, await self.accounts.check(connection, entry, account_id))

    async def _linked(self, connection: AsyncConnection, entry: Entry, found: Found | None) -> None:
        row = await self._row(connection, entry)
        if found is not None:
            await self._take_over(connection, row, found)
        await scim_table.write_entry(connection, row, done=False, former_address=None, former_since=None)

    async def _nobody(self, entry: Entry) -> None:
        """There is no account of the tenant's: the person never signed in, or it is gone."""
        async with self.unit_of_work.transaction(self.context) as connection:
            row = await self._row(connection, entry)
            if row.deleted:
                await scim_table.drop_entry(connection, row.id)
            else:
                await scim_table.write_entry(connection, row, done=True, account_id=None, shut_out=False, refused=None)

    # ---- out --------------------------------------------------------------------------------------------------- #

    async def _shut_out(self, entry: Entry, account_id: UUID) -> None:
        async with self.accounts.locked(account_id) as connection:  # the mark first, in a transaction of its own
            found = await self.accounts.check(connection, entry, account_id)
            if found is not None:
                row = await self._row(connection, entry)
                shutting_out = found.enabled and not found.elsewhere
                await self._take_over(connection, row, found, shutting_out=shutting_out)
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
            async with asyncio.timeout(CHANGE_SECONDS):
                found = await self.accounts.check(connection, entry, account_id)
            if found is None or found.elsewhere:  # since the first transaction: the next run decides again
                raise _Stale
            await keep_an_admin(
                connection,
                self.context,
                self.organization.id,
                account_id,
                directory=self.directory,
                idle_seconds=IDLE_SECONDS,
            )
            row = await self._row(connection, entry)
            await disable_member(connection, str(account_id))
            if row.shut_out:  # else somebody else shut them out, before or meanwhile, and that is recorded there
                await self._record(connection, DEACTIVATED, account_id, row)
            await scim_table.write_entry(connection, row, done=True, refused=None, **_forgotten(row))
            async with asyncio.timeout(CHANGE_SECONDS):
                await self.directory.disable_user(account_id)
                await self.directory.end_sessions(account_id)

    async def _leave(self, entry: Entry, account_id: UUID) -> None:
        """Remove somebody who is another tenant's member too from this one, and from this one only."""
        try:
            await remove_member(
                self.unit_of_work, self.context, user_id=account_id, actor=self.actor, directory=self.directory
            )
        except LastTenantAdmin as error:
            await self._refused(entry, account_id, error.code)
        except ManagedMember as error:
            # Keycloak would delete the account, which the other tenant has too. Out of the session, they come back in
            # only if the company's provider still admits them.
            await self.directory.end_sessions(account_id)
            await self._refused(entry, account_id, error.code)
        else:
            await self._nobody(entry)

    async def _refused(self, entry: Entry, account_id: UUID, code: str) -> None:
        logger.warning(
            "somebody inactive in the directory keeps their access",
            extra={"tenant_id": str(self.context.tenant_id), "user_id": str(account_id), "code": code},
        )
        async with self.unit_of_work.transaction(self.context) as connection:
            row = await self._row(connection, entry)
            if row.refused != code:  # once, and not on each day that it is tried again
                await self._record(connection, REFUSED, account_id, row, code=code)
            await scim_table.write_entry(connection, row, done=True, shut_out=False, refused=code, **_forgotten(row))

    # ---- back -------------------------------------------------------------------------------------------------- #

    async def _let_in(self, entry: Entry, account_id: UUID) -> None:
        async with self.accounts.locked(account_id) as connection:
            found = await self.accounts.check(connection, entry, account_id)
            if found is not None:
                row = await self._row(connection, entry)  # locked until they are in: whoever clears the mark waits
                shut_out = await self._take_over(connection, row, found)
                if shut_out and (row.address or "").rpartition("@")[2] in await proven_domains(connection):
                    await self._enable(connection, row, account_id)
                else:
                    await scim_table.write_entry(connection, row, done=True, refused=None)
        if found is None:
            await self._nobody(entry)

    async def _enable(self, connection: AsyncConnection, row: Entry, account_id: UUID) -> None:
        roles = await self.directory.roles_of(account_id)
        federated = await self.directory.is_federated(account_id)
        await scim_table.list_as_active(connection, str(account_id), roles, federated=federated)
        await self._record(connection, REACTIVATED, account_id, row)
        await scim_table.write_entry(connection, row, done=True, shut_out=False, refused=None)
        await self.directory.enable_user(account_id)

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


def _changes(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    organization: Organization,
    actor: Actor,
    directory: ScimDirectory,
) -> _Changes:
    accounts = Accounts(unit_of_work, context, organization, directory)
    return _Changes(unit_of_work, context, organization, actor, directory, accounts)


def _forgotten(entry: Entry) -> dict[str, object]:
    """Of somebody deleted nothing stays but the account's id, once it is known, and the digest."""
    return {"address": None} if entry.deleted else {}
