"""Making a requested change of a tenant's members in the identity provider: the identity worker's side (issue #77,
ADR-0023).

The worker's credential reaches every user of the realm, so each change starts from the tenant of the verified grant and
is checked with the identity provider before anything is written: the target must belong to that tenant's organization,
and to no other when roles change, since roles belong to the user (08 §3).

An invited user gets an account that is a member of the organization and holds no role, so their token names the tenant
and opens nothing. Accepting grants the roles. The identity provider mails the link that confirms the address and sets
the password: neither passes through here. The account is made and then added to the organization, never registered
through the identity provider's own invitation: that makes a managed member, whose removal deletes the account.

Changes to one user run one at a time, under a lock on the user, whatever their tenant. Every step can be repeated: a
change that failed in between is completed by the next attempt. An invitation that was written is only mailed again, so
one cancelled meanwhile stays cancelled.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.ids import uuid7
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.tenancy.application.member_requests import open_invitation
from horizon.modules.tenancy.application.member_roles import (
    CHANGE_SECONDS,
    IDLE_SECONDS,
    RoleDirectory,
    set_member_roles,
)
from horizon.modules.tenancy.application.organizations import Organization
from horizon.modules.tenancy.application.revocation import MemberDirectory, remove_member
from horizon.modules.tenancy.domain.errors import (
    IdentityProviderUnavailable,
    InvitationNotFound,
    InvitationNotPossible,
    MemberChanged,
    MemberChangeNotFound,
    MemberExists,
    MemberNotFound,
    OwnMembership,
    TenancyError,
    TenantNotFound,
    UserNotFound,
)
from horizon.modules.tenancy.domain.members import (
    INVITATION_TTL,
    ChangeKind,
    ChangeStatus,
    Member,
    MemberChange,
    MemberState,
)
from horizon.modules.tenancy.infrastructure import members_table
from horizon.modules.tenancy.infrastructure.member_lock import lock_email, lock_user

_DECISIONS = 5  # times a change is decided again because the member changed under it


@dataclass(frozen=True, slots=True)
class Account:
    """A user of the identity provider."""

    id: UUID
    email: str | None
    enabled: bool


class MembersDirectory(MemberDirectory, RoleDirectory, Protocol):
    """The identity provider's users and memberships, as inviting them needs."""

    async def find_account(self, email: str) -> Account | None:
        """The user with exactly this address."""
        ...

    async def get_account(self, user_id: UUID) -> Account:
        """Raises `UserNotFound`."""
        ...

    async def create_account(self, email: str, locale: str) -> UUID:
        """A user with this address who has yet to confirm it and set a password. Raises `InvitationNotPossible` for
        an address the identity provider does not take."""
        ...

    async def set_locale(self, user_id: UUID, locale: str) -> None:
        """The language of the user's mail."""
        ...

    async def is_federated(self, user_id: UUID) -> bool:
        """Whether the user signs in through a tenant's identity provider."""
        ...

    async def add_member(self, organization_id: str, user_id: UUID) -> None:
        """Make the user a member; one who is stays one."""
        ...

    async def mail_access_link(self, user_id: UUID) -> None:
        """Mail the user a link, for `INVITATION_TTL`, to confirm the address and to set a password if they have
        none."""
        ...

    async def members_of(self, organization_id: str) -> list[Account]:
        """Every member of the organization."""
        ...


async def apply_change(
    unit_of_work: UnitOfWork, context: TenantContext, change_id: UUID, *, actor: Actor, directory: MembersDirectory
) -> ChangeStatus:
    """Make the change and record how it ended. A refusal ends it as failed with the refusal's code. Raises
    `MemberChangeNotFound`, or `IdentityProviderUnavailable`, which a retry can get past."""
    async with unit_of_work.transaction(context) as connection:
        await members_table.end_lost_changes(connection)  # the tenant's others too: their addresses go
    changes = _Changes(unit_of_work, context, actor, directory)
    try:
        for _ in range(_DECISIONS):
            async with unit_of_work.transaction(context) as connection:
                change = await members_table.get_change(connection, change_id)
            if change is None:
                raise MemberChangeNotFound("no such change")
            if change.status is not ChangeStatus.RUNNING:
                return change.status  # an earlier attempt finished it
            try:
                await changes.make(change)
                break
            except _Stale:  # another change of the member came first: decide again from what it left
                continue
        else:
            raise IdentityProviderUnavailable("the member keeps changing")
    except (MemberChangeNotFound, IdentityProviderUnavailable):
        raise
    except TenancyError as error:
        await fail_change(unit_of_work, context, change_id, error.code)
        return ChangeStatus.FAILED
    async with unit_of_work.transaction(context) as connection:
        await members_table.finish_change(connection, change_id, error_code=None)
    return ChangeStatus.DONE


async def fail_change(unit_of_work: UnitOfWork, context: TenantContext, change_id: UUID, error_code: str) -> None:
    """End a change that could not be made. Raises `MemberChangeNotFound`."""
    async with unit_of_work.transaction(context) as connection:
        if await members_table.get_change(connection, change_id) is None:
            raise MemberChangeNotFound("no such change")
        await members_table.finish_change(connection, change_id, error_code=error_code)


async def sync_members(unit_of_work: UnitOfWork, context: TenantContext, *, directory: MembersDirectory) -> int:
    """Make the tenant's list of members the identity provider's, for a tenant whose members came another way (an
    operator, its own identity provider). Pending invitations stay. How many members it found. Raises
    `TenantNotFound`, `OrganizationConflict` or `IdentityProviderUnavailable`."""
    organization = await _organization(context, directory)
    async with unit_of_work.transaction(context) as connection:
        known = await members_table.member_users(connection)
    found = {str(account.id): account for account in await directory.members_of(organization.id)}
    listed = 0
    for user_id in sorted(known | found.keys()):
        async with unit_of_work.transaction(context) as connection:
            await lock_user(connection, UUID(user_id), idle_seconds=IDLE_SECONDS)
            # Read again under the lock: they may have been changed or removed since the list was made.
            try:
                member_of = {each.id for each in await directory.organizations_of(UUID(user_id))}
            except UserNotFound:
                member_of = set()
            if organization.id not in member_of:
                await members_table.delete_member(connection, user_id)
                continue
            account = found.get(user_id) or await directory.get_account(UUID(user_id))
            member = Member(
                id=uuid7(),
                user_id=user_id,
                email=account.email,
                locale=None,
                roles=await directory.roles_of(UUID(user_id)),
                state=MemberState.ACTIVE if account.enabled else MemberState.DISABLED,
                expires_at=None,
            )
            await members_table.write_member(connection, context.tenant_id, member)
            listed += 1
    return listed


async def _organization(context: TenantContext, directory: MembersDirectory) -> Organization:
    organization = await directory.organization_of_tenant(context.tenant_id)
    if organization is None:
        raise TenantNotFound("no organization names this tenant")
    return organization


class _Stale(Exception):
    """The member is no longer what the change was decided from."""


@dataclass(frozen=True, slots=True)
class _Changes:
    """Each step decides from the member as it reads it, then takes the lock on the user and reads it again: `_Stale`
    when it changed in between. An invitation takes the lock on the address first, then the user's."""

    unit_of_work: UnitOfWork
    context: TenantContext
    actor: Actor
    directory: MembersDirectory

    async def make(self, change: MemberChange) -> None:
        if change.kind is ChangeKind.INVITE:
            await self._invite(change)
            return
        async with self.unit_of_work.transaction(self.context) as connection:
            member = await members_table.get_member(connection, change.member_id)
        if change.kind is ChangeKind.ACCEPT:
            await self._accept(change, member)
        elif change.kind is ChangeKind.ROLES:
            await self._change_roles(change, member)
        elif member is not None:  # an earlier attempt, or another removal, was first
            await self._remove(change, member)

    def _still(self, member: Member) -> Callable[[AsyncConnection], Awaitable[None]]:
        async def check(connection: AsyncConnection) -> None:
            if await members_table.get_member(connection, member.id) != member:
                raise _Stale

        return check

    # ---- invitations --------------------------------------------------------------------------------------- #

    async def _invite(self, change: MemberChange) -> None:
        if change.invited_member is None:
            user_id = await self._write_invitation(change)
        else:  # an earlier attempt wrote it and could not mail it
            async with self.unit_of_work.transaction(self.context) as connection:
                member = await members_table.get_member(connection, change.invited_member)
            if member is None or member.state is not MemberState.INVITED:
                raise InvitationNotFound("the invitation was cancelled meanwhile")
            user_id = UUID(member.user_id)
        await self.directory.mail_access_link(user_id)  # after the commit: no mail for an invitation that is not there

    async def _write_invitation(self, change: MemberChange) -> UUID:
        if change.email is None or change.locale is None:
            raise InvitationNotPossible("the invitation has no address")
        organization = await _organization(self.context, self.directory)
        try:
            async with self.unit_of_work.transaction(self.context) as connection:
                await lock_email(connection, change.email, idle_seconds=IDLE_SECONDS)
                async with asyncio.timeout(CHANGE_SECONDS):
                    account = await self.directory.find_account(change.email)
                    user_id = (
                        await self.directory.create_account(change.email, change.locale)
                        if account is None
                        else account.id
                    )
                await lock_user(connection, user_id, idle_seconds=IDLE_SECONDS)
                latest = await members_table.get_change(connection, change.id)
                if latest != change:  # an attempt given up went on, and wrote it
                    raise _Stale
                known = await members_table.member_of_email(connection, change.email)
                if known is not None and (
                    known.state is not MemberState.INVITED
                    # An address without an account: the invited one is gone, and the new one takes its place.
                    or (account is not None and known.user_id != str(user_id))
                ):
                    raise MemberExists("this address is already a member's")
                async with asyncio.timeout(CHANGE_SECONDS):
                    if account is None:
                        await self.directory.add_member(organization.id, user_id)
                    else:
                        await self._bring_in(organization, user_id, change.locale)
                member_id = await members_table.write_invited(
                    connection,
                    self.context.tenant_id,
                    Member(
                        id=change.member_id,
                        user_id=str(user_id),
                        email=change.email,
                        locale=change.locale,
                        roles=change.roles,
                        state=MemberState.INVITED,
                        expires_at=datetime.now(UTC) + INVITATION_TTL,
                    ),
                )
                if member_id is None:
                    raise MemberExists("this address is already a member's")
                await members_table.mark_invited(connection, change.id, member_id)
                await self._record_invited(connection, change, str(user_id))
        except TimeoutError as error:
            raise IdentityProviderUnavailable("the identity provider took too long") from error
        return user_id

    async def _bring_in(self, organization: Organization, user_id: UUID, locale: str) -> None:
        """Make an account that exists a member of the organization with no role. An account of another tenant, a
        disabled one and a federated one are refused alike. The caller holds the lock on the user."""
        account = await self.directory.get_account(user_id)
        tenants = {each.id for each in await self.directory.organizations_of(user_id)}
        if not account.enabled or tenants - {organization.id} or await self.directory.is_federated(user_id):
            raise InvitationNotPossible("this address cannot be invited")
        held = await self.directory.roles_of(user_id)
        if organization.id in tenants:
            if held:
                raise MemberExists("this address is already a member's")
        else:
            # What the account could do in a tenant it has left never comes along.
            if held:
                await self.directory.revoke_roles(user_id, held)
            await self.directory.end_sessions(user_id)
            await self.directory.add_member(organization.id, user_id)
        await self.directory.set_locale(user_id, locale)

    async def _record_invited(self, connection: AsyncConnection, change: MemberChange, user_id: str) -> None:
        details: dict[str, str | int | None] = {"change_id": str(change.id), "roles": ",".join(sorted(change.roles))}
        target = ("user", user_id)
        await record(connection, self.context.tenant_id, self.actor, "member.invited", target=target, details=details)

    async def _accept(self, change: MemberChange, member: Member | None) -> None:
        if member is None or member.user_id != change.requested_by:
            raise InvitationNotFound("the invitation is gone")
        if member.state is MemberState.ACTIVE:
            return  # an earlier attempt granted the roles
        if not open_invitation(member, change.created_at):  # accepted in time, however long the worker took
            raise InvitationNotFound("the invitation has expired")
        await self._grant(change, member, member.roles, end_sessions=False)

    # ---- members ------------------------------------------------------------------------------------------- #

    async def _change_roles(self, change: MemberChange, member: Member | None) -> None:
        if member is None:
            raise MemberNotFound("the member is gone")
        if member.user_id == change.requested_by:
            raise OwnMembership("nobody changes their own roles")
        if member.roles == change.roles and change.roles != change.roles_before:
            return  # an earlier attempt changed them
        if member.roles != change.roles_before:
            raise MemberChanged("the member's roles changed meanwhile")
        if member.state is not MemberState.INVITED:
            await self._grant(change, member, change.roles)
            return
        async with self.unit_of_work.transaction(self.context) as connection:  # what accepting will grant
            await lock_user(connection, UUID(member.user_id), idle_seconds=IDLE_SECONDS)
            await self._still(member)(connection)
            await members_table.write_invited_roles(connection, member.id, change.roles)
            await self._record_invited(connection, change, member.user_id)

    async def _grant(
        self, change: MemberChange, member: Member, roles: frozenset[str], *, end_sessions: bool = True
    ) -> None:
        await set_member_roles(
            self.unit_of_work,
            self.context,
            user_id=UUID(member.user_id),
            roles=roles,
            actor=self.actor,
            directory=self.directory,
            end_sessions=end_sessions,
            change_id=change.id,
            check=self._still(member),
        )

    async def _remove(self, change: MemberChange, member: Member) -> None:
        if member.user_id == change.requested_by:
            raise OwnMembership("nobody removes themselves")
        try:
            await remove_member(
                self.unit_of_work,
                self.context,
                user_id=UUID(member.user_id),
                actor=self.actor,
                directory=self.directory,
                change_id=change.id,
                check=self._still(member),
            )
        except UserNotFound:  # deleted at the identity provider: only the list still has them
            async with self.unit_of_work.transaction(self.context) as connection:
                await members_table.delete_member(connection, member.user_id)
                await record(
                    connection,
                    self.context.tenant_id,
                    self.actor,
                    "member.removed",
                    target=("user", member.user_id),
                    details={"membership": "absent", "change_id": str(change.id)},
                )
