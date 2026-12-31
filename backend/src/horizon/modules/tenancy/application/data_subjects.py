"""Answering a user who asks for their data, its correction or its deletion (08-multi-tenancy-and-security §8,
ADR-0027; runbook docs/04-operations/data-subject-requests.md).

An operator runs these for one user, after a person decided and confirmed who is asking. The account is in the identity
provider; the rest is in the tenants' tables, at the places `horizon.core.personal_data` names. Every tenant with an
organization is searched, closed ones too, and not only the user's own: a tenant they left still has their notices and
their id. Each tenant is read and changed in one transaction of its own, which also records the event there.

All three can be run again after a failure. The account is the last thing a deletion removes: it holds the address that
the other places are found by, and until then the user is locked out but the request can be completed.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.permissions import TENANT_ADMIN
from horizon.core.personal_data import KEPT_ELSEWHERE, USER_DATA, OnDeletion
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.tenancy.application.organizations import Account, Organization
from horizon.modules.tenancy.application.revocation import IDLE_SECONDS
from horizon.modules.tenancy.application.tenant_admins import CHECK_SECONDS, AdminDirectory, has_admin
from horizon.modules.tenancy.domain.closing import valid_reference
from horizon.modules.tenancy.domain.data_subjects import Correction, shown_event
from horizon.modules.tenancy.domain.errors import (
    AccountEmailMismatch,
    AddressTaken,
    FederatedUser,
    IdentityProviderUnavailable,
    LastTenantAdmin,
    UserNotFound,
)
from horizon.modules.tenancy.infrastructure.member_lock import lock_admins, lock_user
from horizon.modules.tenancy.infrastructure.user_data import (
    Person,
    address_of_another,
    correct_email,
    count_rows,
    forget_rows,
    listed_email,
    person_in_tenant,
    read_rows,
)

LAST_TOKEN_SECONDS = 330  # an access token given before the sessions ended works for 5 minutes: 08 §2
Contexts = Callable[[UUID], TenantContext]


class SubjectDirectory(AdminDirectory, Protocol):
    """The identity provider's users, as a data subject request needs them."""

    async def tenant_organizations(self) -> Sequence[Organization]:
        """Every organization that names a tenant, disabled or not."""
        ...

    async def account_data(self, user_id: UUID) -> Mapping[str, object]:
        """What the account holds about its user, without a secret. Raises `UserNotFound`."""
        ...

    async def find_account(self, email: str) -> Account | None: ...

    async def is_federated(self, user_id: UUID) -> bool: ...

    async def correct_account(self, user_id: UUID, correction: Correction) -> None:
        """A new address is unverified until its owner confirms it. Raises `AddressTaken` or `UserNotFound`."""
        ...

    async def disable_user(self, user_id: UUID) -> None: ...

    async def end_sessions(self, user_id: UUID) -> None: ...

    async def delete_account(self, user_id: UUID) -> None:
        """Delete the user for good; one already gone is no error."""
        ...


@dataclass(frozen=True, slots=True)
class Export:
    document: dict[str, object]  # JSON-ready but for ids, times and addresses
    tenants: list[UUID]  # whose audit logs record it


@dataclass(frozen=True, slots=True)
class Deletion:
    tenants: list[UUID]  # whose audit logs record it
    deleted: int
    cleared: int
    without_admin: list[UUID]


async def export_user(
    unit_of_work: UnitOfWork,
    *,
    user_id: UUID,
    reference: str,
    actor: Actor,
    directory: SubjectDirectory,
    contexts: Contexts,
    of_suppliers: bool = False,
) -> Export:
    """Everything the product holds about the user and about nobody else, and record `user.data_exported`, with counts
    only, in each tenant that holds something. The event is written before the caller has the data, so none is handed
    over without one. Raises `InvalidReference`, `UserNotFound` or `IdentityProviderUnavailable`."""
    reference = valid_reference(reference)
    account = await directory.account_data(user_id)
    email = (await directory.get_account(user_id)).email
    member_of = {each.tenant_id for each in await directory.organizations_of(user_id)}
    tenants: list[dict[str, object]] = []
    recorded: list[UUID] = []
    for tenant_id, organization in await _tenants(directory):
        async with unit_of_work.transaction(contexts(tenant_id)) as connection:
            person = await person_in_tenant(connection, str(user_id), None if of_suppliers else _lower(email))
            parts = await _parts(connection, person)
            if not parts and tenant_id not in member_of:
                continue
            rows = sum(len(records) for _, records in parts)
            details: dict[str, str | int | None] = {"reference": reference, "rows": rows}
            await record(connection, tenant_id, actor, "user.data_exported", target=("user", user_id), details=details)
        recorded.append(tenant_id)
        tenants.append(
            {
                "tenant_id": tenant_id,
                "organization": organization.alias,
                "member": tenant_id in member_of,
                "data": [{"purpose": purpose, "records": records} for purpose, records in parts],
            }
        )
    document: dict[str, object] = {
        "format": 1,
        "user_id": user_id,
        "account": {"purpose": "Signing in, and knowing who did what", "data": account},
        "tenants": tenants,
        "not_included": [
            "Sign-in events of the last 30 days: ask for them",
            "Business data of the organizations, for which each organization answers",
        ],
        "kept_after_a_deletion": [
            {"what": what, "how_long": how_long, "why": why} for what, how_long, why in kept_after_deletion()
        ],
    }
    return Export(document, recorded)


async def correct_user(
    unit_of_work: UnitOfWork,
    *,
    user_id: UUID,
    correction: Correction,
    reference: str,
    actor: Actor,
    directory: SubjectDirectory,
    contexts: Contexts,
    of_suppliers: bool = False,
) -> list[UUID]:
    """Correct the account, then the address each tenant has, and record `user.corrected` with the names of the fields
    there: the tenants it was recorded in. A new address ends the user's sessions, and signing in again takes
    confirming it. Before anything changes, raises `InvalidReference`, `UserNotFound`, `AddressTaken`, or
    `FederatedUser` for someone whose tenant's identity provider holds their profile."""
    reference = valid_reference(reference)
    if await directory.is_federated(user_id):
        raise FederatedUser("the tenant's identity provider holds this user's profile, and would write it over: there")
    member_of = {each.tenant_id for each in await directory.organizations_of(user_id)}
    tenants = [tenant_id for tenant_id, _ in await _tenants(directory)]
    concerned = [
        tenant_id
        for tenant_id in tenants
        # The check comes first: it also refuses an address that is another member's there.
        if await _corrects(unit_of_work, contexts(tenant_id), user_id, correction, of_suppliers=of_suppliers)
        or tenant_id in member_of
    ]
    if correction.email is not None:
        holder = await directory.find_account(correction.email)
        if holder is not None and holder.id != user_id:
            raise AddressTaken("another account has this address")
    await directory.correct_account(user_id, correction)
    if correction.email is not None:  # also when the account has it already: an earlier call may have stopped here
        await directory.end_sessions(user_id)
    details: dict[str, str | int | None] = {"reference": reference, "fields": ",".join(correction.fields)}
    for tenant_id in concerned:
        try:
            async with unit_of_work.transaction(contexts(tenant_id)) as connection:
                await lock_user(connection, user_id, idle_seconds=IDLE_SECONDS)
                if correction.email is not None:
                    person = await person_in_tenant(connection, str(user_id), None)
                    await correct_email(connection, person, correction.email)
                await record(connection, tenant_id, actor, "user.corrected", target=("user", user_id), details=details)
        except IntegrityError:  # `from None`: the database's error names the address
            raise AddressTaken(
                "the account is corrected, and meanwhile another member of one of the user's tenants got this address"
            ) from None
    return concerned


async def delete_user(
    unit_of_work: UnitOfWork,
    *,
    user_id: UUID,
    email: str,
    reference: str,
    leave_without_admin: bool,
    actor: Actor,
    directory: SubjectDirectory,
    contexts: Contexts,
    pause: Callable[[float], Awaitable[object]] = asyncio.sleep,
    of_suppliers: bool = False,
) -> Deletion:
    """Delete the user's data in every tenant, then the account. There is no way back.

    `email` must be the user's own, so a mistyped id deletes nobody. The tenants' last admin is refused
    (`LastTenantAdmin`) unless `leave_without_admin`. Both, `InvalidReference` and `UserNotFound` come before anything
    changes. Then the user is locked out, and `pause` waits until their last access token has expired, so that no
    request writes a row again.

    A call that stopped half-way is completed by the same call, which records its events again. That works without the
    account too: after a restore of the database, or when an administrator deleted the account by hand."""
    reference = valid_reference(reference)
    address = email.strip().lower()
    found = await _find(unit_of_work, user_id, address, directory, contexts, of_suppliers=of_suppliers)
    without_admin: list[UUID] = []
    if found.has_account:
        without_admin = await _lock_out(
            unit_of_work, user_id, found.organizations, directory, contexts, leave_without_admin=leave_without_admin
        )
        await pause(LAST_TOKEN_SECONDS)
        if of_suppliers:  # who invited them meanwhile, and had found the account before it was locked
            found = await _find(unit_of_work, user_id, address, directory, contexts, of_suppliers=True)
    deleted = cleared = 0
    for tenant_id in found.tenants:
        async with unit_of_work.transaction(contexts(tenant_id)) as connection:
            await lock_user(connection, user_id, idle_seconds=IDLE_SECONDS)
            person = await person_in_tenant(connection, str(user_id), None if of_suppliers else found.email)
            gone = await _forget(connection, person, OnDeletion.DELETE, OnDeletion.CLEAR)
            details: dict[str, str | int | None] = {
                "reference": reference,
                "rows_deleted": gone[OnDeletion.DELETE],
                "rows_cleared": gone[OnDeletion.CLEAR],
            }
            if tenant_id in without_admin:
                details["tenant_admins"] = "none left"
            await record(connection, tenant_id, actor, "user.data_deleted", target=("user", user_id), details=details)
        deleted += gone[OnDeletion.DELETE]
        cleared += gone[OnDeletion.CLEAR]
    await directory.delete_account(user_id)
    for tenant_id in found.tenants:
        async with unit_of_work.transaction(contexts(tenant_id)) as connection:
            await record(
                connection,
                tenant_id,
                actor,
                "user.account_deleted",
                target=("user", user_id),
                details={"reference": reference},
            )
    return Deletion(found.tenants, deleted, cleared, without_admin)


def kept_after_deletion() -> list[tuple[str, str, str]]:
    """What stays after a deletion: (what, how long, why)."""
    kept = [each for each in USER_DATA if each.on_deletion is OnDeletion.KEEP]
    return [(f"{each.table}: {each.purpose}", each.kept_for, each.reason) for each in kept] + list(KEPT_ELSEWHERE)


@dataclass(frozen=True, slots=True)
class _Found:
    """Where a user to delete is."""

    has_account: bool
    email: str | None  # confirmed to be the user's; None when nothing says what it is
    organizations: Mapping[UUID, Organization]  # by tenant, those the user is a member of
    tenants: list[UUID]  # that hold something about the user, or have them as a member


async def _find(
    unit_of_work: UnitOfWork,
    user_id: UUID,
    address: str,
    directory: SubjectDirectory,
    contexts: Contexts,
    *,
    of_suppliers: bool,
) -> _Found:
    """Raises `AccountEmailMismatch` when the address is not the user's, and `UserNotFound` when nothing has the id."""
    tenants = [tenant_id for tenant_id, _ in await _tenants(directory)]
    organizations: dict[UUID, Organization] = {}
    email: str | None = None
    has_account = True
    try:
        email = _lower((await directory.get_account(user_id)).email)
        organizations = {each.tenant_id: each for each in await directory.organizations_of(user_id) if each.tenant_id}
    except UserNotFound:
        has_account = False
    for tenant_id in tenants if email is None else ():  # no account to compare with: the tenants' lists may have it
        async with unit_of_work.transaction(contexts(tenant_id)) as connection:
            email = email or _lower(await listed_email(connection, str(user_id)))
    if email is not None and email != address:
        raise AccountEmailMismatch("the e-mail is not this user's")
    # An address that nothing confirmed finds no rows: they could be someone else's. The id does.
    concerned = []
    for tenant_id in tenants:
        async with unit_of_work.transaction(contexts(tenant_id)) as connection:
            person = await person_in_tenant(connection, str(user_id), None if of_suppliers else email)
            if tenant_id in organizations or await _holds(connection, person):
                concerned.append(tenant_id)
    if not has_account and not concerned:
        raise UserNotFound("no account and no tenant has this user")
    return _Found(has_account, email, organizations, concerned)


async def _tenants(directory: SubjectDirectory) -> list[tuple[UUID, Organization]]:
    found = {each.tenant_id: each for each in await directory.tenant_organizations() if each.tenant_id is not None}
    return sorted(found.items())


def _lower(email: str | None) -> str | None:
    return None if email is None else email.lower()


async def _parts(connection: AsyncConnection, person: Person) -> list[tuple[str, list[dict[str, object]]]]:
    """What the bound tenant holds about the person, by purpose. Empty parts are left out."""
    parts = []
    for place in USER_DATA:
        records = await read_rows(connection, place, person) if place.exports else []
        if place.table == "audit.events":
            records = [shown_event(each, person.user_id, person.ids) for each in records]
        if records:
            parts.append((place.purpose, records))
    return parts


async def _holds(connection: AsyncConnection, person: Person) -> bool:
    for place in USER_DATA:
        if place.exports and await count_rows(connection, place, person):
            return True
    return False


async def _forget(connection: AsyncConnection, person: Person, *ways: OnDeletion) -> dict[OnDeletion, int]:
    gone = dict.fromkeys(ways, 0)
    for place in USER_DATA:
        if place.on_deletion in gone:
            gone[place.on_deletion] += await forget_rows(connection, place, person)
    return gone


async def _corrects(
    unit_of_work: UnitOfWork, context: TenantContext, user_id: UUID, correction: Correction, *, of_suppliers: bool
) -> bool:
    """Whether the tenant lists the user. Raises `AddressTaken` when the new address is another member's there."""
    async with unit_of_work.transaction(context) as connection:
        listed = (await person_in_tenant(connection, str(user_id), None)).listed
        taken = listed and correction.email
        if taken and await address_of_another(connection, taken, str(user_id), of_suppliers=of_suppliers):
            raise AddressTaken("another member of one of the user's tenants has this address")
        return listed


async def _lock_out(
    unit_of_work: UnitOfWork,
    user_id: UUID,
    organizations: Mapping[UUID, Organization],
    directory: SubjectDirectory,
    contexts: Contexts,
    *,
    leave_without_admin: bool,
) -> list[UUID]:
    """Disable the user and end their sessions, holding the lock on the admins of each of their tenants, so two admins
    who leave at once do not count on each other. The tenants left without an admin."""
    alone: list[UUID] = []
    async with AsyncExitStack() as held:
        try:
            async with asyncio.timeout(CHECK_SECONDS):
                account = await directory.get_account(user_id)
                admin = TENANT_ADMIN in await directory.roles_of(user_id)
            for number, tenant_id in enumerate(sorted(organizations) if admin else ()):
                connection = await held.enter_async_context(unit_of_work.transaction(contexts(tenant_id)))
                if number == 0:  # one lock for the whole user: a second connection would wait for the first
                    await lock_user(connection, user_id, idle_seconds=IDLE_SECONDS)
                await lock_admins(connection, tenant_id, idle_seconds=IDLE_SECONDS)
                async with asyncio.timeout(CHECK_SECONDS):
                    if not await has_admin(
                        connection, organizations[tenant_id].id, directory=directory, besides=user_id
                    ):
                        alone.append(tenant_id)
        except TimeoutError as error:
            raise IdentityProviderUnavailable("the identity provider took too long to say who is an admin") from error
        # A disabled admin was not counted on any more, so they are not refused: an earlier call may have disabled them.
        if alone and account.enabled and not leave_without_admin:
            raise LastTenantAdmin(
                f"the user is the last tenant admin of {', '.join(str(each) for each in alone)}: "
                "the customer names another first"
            )
        await directory.disable_user(user_id)
        await directory.end_sessions(user_id)
    return alone
