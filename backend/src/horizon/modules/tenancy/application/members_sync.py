"""Comparing a tenant's list of members with the identity provider, and correcting the list (issue #511, ADR-0023).

It changes nothing at the identity provider. Everything is read before anything is written, and one transaction makes
the corrections, so a failure leaves the list as it was. No answer that is empty, cut short or an error removes a
member:

- the identity provider's own count of the members, before and after its pages, must be the number of users read;
- a listed user missing from the pages is asked about alone, and goes only when the identity provider says that they are
  not a member, or that they do not exist;
- corrections that would cost the tenant too many members are not made (`too_many_losses`), unless an operator accepts
  them.

The transaction locks each user it corrects, in the order of their ids, and then reads them again in both places: an
invitation, a role change, a removal or a deletion made meanwhile is never overwritten with an older answer. Those take
the same locks, one user each, and this takes no other and waits for none once it writes.
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from itertools import batched
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.ids import uuid7
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.tenancy.application.member_changes import MembersDirectory
from horizon.modules.tenancy.application.organizations import Account, Organization
from horizon.modules.tenancy.domain.errors import (
    IdentityProviderUnavailable,
    MembersSyncRefused,
    TenantNotFound,
    UserNotFound,
)
from horizon.modules.tenancy.domain.members import Member
from horizon.modules.tenancy.domain.members_sync import (
    MAX_CORRECTIONS,
    MAX_MEMBERS,
    Correction,
    Standing,
    correction,
    loses_its_admins,
    too_many_losses,
)
from horizon.modules.tenancy.infrastructure import members_table, sso_table
from horizon.modules.tenancy.infrastructure.member_lock import lock_user

LIST_CORRECTED = "member.list_corrected"
AT_ONCE = 8  # users the identity provider is asked about at the same time
# The most it may take to say again what the locked users are. 1,000 took about 30 seconds on a developer's PC, and
# MAX_CORRECTIONS are twice that. Meanwhile another change of one of these users waits, and is tried again.
AGAIN_SECONDS = 180
IDLE_SECONDS = AGAIN_SECONDS + 30  # so the server never ends the transaction, and its locks, in between


@dataclass(frozen=True, slots=True)
class Synced:
    members: int  # the organization has
    corrections: int = 0
    lost_its_admins: bool = False  # the list had an active tenant admin, and the identity provider has none
    closed: bool = False  # the organization is disabled (ADR-0026): nothing was compared


async def sync_members(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    *,
    actor: Actor,
    directory: MembersDirectory,
    in_parts: bool = False,
    accept_losses: bool = False,
) -> Synced:
    """Make the tenant's list of members the identity provider's, with a `member.list_corrected` event for each member
    corrected. Open invitations stay. Raises `MembersSyncRefused` when a person must look first, `TenantNotFound`,
    `OrganizationConflict` or `IdentityProviderUnavailable`; the list is then as it was.

    For an operator: `accept_losses` makes corrections that cost the tenant many members, and `in_parts` makes more of
    them than one transaction takes, in several, each of them whole."""
    organization = await directory.organization_of_tenant(context.tenant_id)
    if organization is None:
        raise TenantNotFound("no organization names this tenant")
    if not organization.enabled:
        return Synced(members=0, closed=True)
    async with unit_of_work.transaction(context) as connection:
        listed = {each.user_id: each for each in await members_table.all_members(connection)}
        # Nobody came through a provider that was never connected, and then nobody is asked about.
        connected = await sso_table.get_connection(connection) is not None
    accounts = await _every_member(directory, organization)
    there = {each.user_id: each for each in await _standings(directory, list(accounts.values()), connected=connected)}
    there |= await _ask(directory, organization, listed.keys() - there.keys(), connected=connected)
    found = _corrections(listed, there, listed.keys() | there.keys())
    _check(listed, found, in_parts=in_parts, accept_losses=accept_losses)
    made: list[Correction] = []
    # Those who go first: an address that one of them had can be another's now.
    found.sort(key=lambda each: each.after is not None)
    for start in range(0, len(found), MAX_CORRECTIONS):
        part, later = found[start : start + MAX_CORRECTIONS], found[start + MAX_CORRECTIONS :]
        made += await _correct(
            unit_of_work,
            context,
            sorted(each.user_id for each in part),
            listed,
            [*made, *later],
            organization,
            actor,
            directory,
            accept_losses=accept_losses,
            connected=connected,
        )
    return Synced(len(accounts), len(made), loses_its_admins(listed, made))


async def _every_member(directory: MembersDirectory, organization: Organization) -> dict[str, Account]:
    """The organization's members, by user id: all of them, or an error."""
    count = await directory.count_members(organization.id)
    if count > MAX_MEMBERS:
        raise MembersSyncRefused(f"the organization has {count} members, and at most {MAX_MEMBERS} are compared")
    accounts = {str(each.id): each for each in await directory.members_of(organization.id)}
    if not count == len(accounts) == await directory.count_members(organization.id):
        raise IdentityProviderUnavailable("the identity provider's members are not as many as it counts; try again")
    return accounts


async def _standings(directory: MembersDirectory, accounts: Sequence[Account], *, connected: bool) -> list[Standing]:
    found: list[Standing] = []
    for some in batched(accounts, AT_ONCE):
        found += await asyncio.gather(*(_standing(directory, each, connected=connected) for each in some))
    return found


async def _standing(directory: MembersDirectory, account: Account, *, connected: bool) -> Standing:
    roles = await directory.roles_of(account.id)
    federated = connected and await directory.is_federated(account.id)
    return Standing(str(account.id), account.email, account.enabled, roles, federated)


async def _ask(
    directory: MembersDirectory, organization: Organization, users: Collection[str], *, connected: bool
) -> dict[str, Standing]:
    """What each of these users is in the organization, asked one by one. Who is not a member is left out."""

    async def one(user_id: str) -> Standing | None:
        user = UUID(user_id)
        try:
            if organization.id not in {each.id for each in await directory.organizations_of(user)}:
                return None
            account = await directory.get_account(user)
        except UserNotFound:
            return None
        return await _standing(directory, account, connected=connected)

    found: dict[str, Standing] = {}
    for some in batched(sorted(users), AT_ONCE):
        answers = await asyncio.gather(*(one(user_id) for user_id in some))
        found |= {each.user_id: each for each in answers if each is not None}
    return found


def _corrections(
    listed: Mapping[str, Member], there: Mapping[str, Standing], users: Collection[str]
) -> list[Correction]:
    found = (correction(listed.get(user_id), there.get(user_id), uuid7()) for user_id in sorted(users))
    return [each for each in found if each is not None]


def _check(
    listed: Mapping[str, Member], corrections: Collection[Correction], *, in_parts: bool, accept_losses: bool
) -> None:
    if not accept_losses and too_many_losses(listed.values(), corrections):
        lost = sum(each.loses for each in corrections)
        raise MembersSyncRefused(f"{lost} of {len(listed)} members would be lost; an operator must look first")
    if not in_parts and len(corrections) > MAX_CORRECTIONS:
        raise MembersSyncRefused(f"{len(corrections)} corrections, and at most {MAX_CORRECTIONS} are made at once")


async def _correct(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    users: Sequence[str],
    listed: Mapping[str, Member],
    others: Collection[Correction],
    organization: Organization,
    actor: Actor,
    directory: MembersDirectory,
    *,
    accept_losses: bool,
    connected: bool,
) -> list[Correction]:
    """Correct these users, in one transaction, from what they are once they are locked. `others` are the corrections of
    the other parts: the limit on losses is on all of them together."""
    try:
        async with unit_of_work.transaction(context) as connection:
            for user_id in users:
                await lock_user(connection, UUID(user_id), idle_seconds=IDLE_SECONDS)
            now = {each.user_id: each for each in await members_table.members_of_users(connection, users)}
            async with asyncio.timeout(AGAIN_SECONDS):
                there = await _ask(directory, organization, users, connected=connected)
            corrections = _corrections(now, there, users)
            _check({**listed, **now}, [*others, *corrections], in_parts=True, accept_losses=accept_losses)
            await _write(connection, context, corrections, actor)
    except TimeoutError as error:
        raise IdentityProviderUnavailable("the identity provider took too long") from error
    except IntegrityError:
        # An address went from one user to another meanwhile. Not chained: the database's message has the address.
        raise IdentityProviderUnavailable("the members changed while they were read; try again") from None
    return corrections


async def _write(
    connection: AsyncConnection, context: TenantContext, corrections: Sequence[Correction], actor: Actor
) -> None:
    await members_table.delete_members(connection, [each.user_id for each in corrections if each.after is None])
    # Before any is written: two members may have exchanged their addresses.
    await members_table.clear_addresses(connection, [each.user_id for each in corrections if each.moves])
    await members_table.put_members(
        connection, context.tenant_id, [each.after for each in corrections if each.after is not None]
    )
    for each in corrections:
        await record(
            connection,
            context.tenant_id,
            actor,
            LIST_CORRECTED,
            target=("user", each.user_id),
            details=_details(each),
        )


def _details(corrected: Correction) -> dict[str, str | int | None]:
    """What an event says: never an address, only whether it changed."""
    before, after = corrected.before, corrected.after
    return {
        "change": "added" if before is None else "removed" if after is None else "changed",
        "roles_before": None if before is None else ",".join(sorted(before.roles)),
        "roles_after": None if after is None else ",".join(sorted(after.roles)),
        "state_before": None if before is None else before.state.value,
        "state_after": None if after is None else after.state.value,
        "address": "changed" if corrected.moves else "same",
        "through_provider": None if after is None else int(after.federated),
    }
