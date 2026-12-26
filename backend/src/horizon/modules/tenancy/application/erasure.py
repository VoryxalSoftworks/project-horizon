"""Erasing a closed tenant in every store (ADR-0028, 08-multi-tenancy-and-security §8).

PostgreSQL decides: it refuses to begin before the waiting period ends, for another closing than the one named, or
while the tenant is on hold, and it is asked again before each piece of another store goes. Everything else is checked
first, and a check that cannot be made is a refusal.

The order is ClickHouse, the lake, the identity provider, then PostgreSQL, which holds the record. Each step starts
from what is there, so the same command goes on after a stop, and later looks for what was written meanwhile. The
organization goes after its members, by which they are found.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID

from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.tenancy.application.organizations import Account, Organization
from horizon.modules.tenancy.domain.closing import Closing
from horizon.modules.tenancy.domain.erasure import Erased, Erasure, ErasurePreview, Held, something
from horizon.modules.tenancy.domain.errors import ErasureRefused, TenantNotFound, UserNotFound
from horizon.modules.tenancy.domain.tenant import Tenant
from horizon.modules.tenancy.infrastructure import erasures_table
from horizon.modules.tenancy.infrastructure.closings_table import last_closing
from horizon.modules.tenancy.infrastructure.tenants_table import select_tenant

HOLDS = "tenancy.retention_holds"
type BeforeEach = Callable[[], Awaitable[None]]


class ErasedStore(Protocol):
    """A store besides PostgreSQL. `name` is how the record of the erasure calls it."""

    @property
    def name(self) -> str: ...

    async def refusals(self) -> Sequence[str]:
        """Why nothing may be erased here now. Raises when the store cannot tell."""
        ...

    async def held(self) -> Held:
        """What it holds of the tenant now."""
        ...

    async def traces(self) -> Sequence[str]:
        """What `held` does not count and a certificate may not leave, once all is erased."""
        ...

    async def forget(self) -> None:
        """Remove what names the tenant and was needed until its certificate was issued. Safe to repeat."""
        ...

    async def erase(self, before_each: BeforeEach) -> int:
        """Erase it all and return how much there was. `before_each` runs before each piece and stops it by raising."""
        ...


class TenantWorkflows(Protocol):
    async def open(self) -> Sequence[str]:
        """The kinds of the tenant's open workflows."""
        ...

    async def terminate(self) -> int: ...


class ErasureDirectory(Protocol):
    """The identity provider, as erasing a tenant needs it."""

    async def organization_of_tenant(self, tenant_id: UUID) -> Organization | None: ...

    async def has_identity_provider(self, organization_id: str) -> bool: ...

    async def members_of(self, organization_id: str) -> Sequence[Account]: ...

    async def organizations_of(self, user_id: UUID) -> Sequence[Organization]:
        """Every organization of the user, disabled ones too. Raises `UserNotFound`."""
        ...

    async def is_managed(self, organization_id: str, user_id: UUID) -> bool:
        """Whether the member goes for good when the membership does."""
        ...

    async def remove_member(self, organization_id: str, user_id: UUID) -> bool: ...

    async def delete_account(self, user_id: UUID) -> None: ...

    async def delete(self, organization_id: str) -> None: ...


@dataclass(frozen=True, slots=True)
class IdentityStore:
    """The tenant's organization and its members. A user of another tenant too only leaves this one.

    `known_users` are the ids that the tenant's audit log names. Someone who left the tenant before may still have an
    account, in no organization. It is not deleted here, since nothing says that it was this tenant's to delete: it is
    named, and an operator answers with `user-delete`. The log outlives the erasure, so it is asked again later."""

    directory: ErasureDirectory
    tenant_id: UUID
    known_users: Callable[[], Awaitable[Sequence[UUID]]]
    name: str = "identity_provider"

    async def refusals(self) -> Sequence[str]:
        organization = await self.directory.organization_of_tenant(self.tenant_id)
        if organization is None:
            return ["no organization of the identity provider names this tenant"]
        found = []
        if organization.enabled:
            found.append("the organization is enabled, so its users can sign in: run tenant-close again")
        if await self.directory.has_identity_provider(organization.id):
            found.append("an identity provider is linked to the organization: delete it in Keycloak's console")
        for member in await self.directory.members_of(organization.id):
            if await self._elsewhere(organization, member) and await self.directory.is_managed(
                organization.id, member.id
            ):
                found.append(f"user {member.id} is of another tenant too, and leaving this one would delete them")
        return [*found, *await self.traces()]

    async def traces(self) -> Sequence[str]:
        return [
            f"user {each} left the tenant before and still has an account, in no organization: run user-delete"
            for each in await self.known_users()
            if await self._in_none(each)
        ]

    async def forget(self) -> None:
        """The organization and its members went with the erasure."""

    async def held(self) -> Held:
        organization = await self.directory.organization_of_tenant(self.tenant_id)
        if organization is None:
            return {"organizations": 0, "users": 0, "users_of_other_tenants": 0}
        members = await self.directory.members_of(organization.id)
        shared = [member for member in members if await self._elsewhere(organization, member)]
        return {
            "organizations": 1,
            "users": len(members) - len(shared),
            "users_of_other_tenants": len(shared),
        }

    async def erase(self, before_each: BeforeEach) -> int:
        organization = await self.directory.organization_of_tenant(self.tenant_id)
        if organization is None:
            return 0
        if organization.enabled:
            raise ErasureRefused("the organization was enabled again: disable it in Keycloak's console")
        members = await self.directory.members_of(organization.id)
        for member in members:
            await before_each()
            if await self._elsewhere(organization, member):  # asked again right before
                await self.directory.remove_member(organization.id, member.id)
            else:
                await self.directory.delete_account(member.id)
        if await self.directory.members_of(organization.id):
            raise ErasureRefused("the organization has members again: run the same command again")
        await before_each()
        await self.directory.delete(organization.id)
        return len(members) + 1

    async def _in_none(self, user_id: UUID) -> bool:
        try:
            return not await self.directory.organizations_of(user_id)
        except UserNotFound:
            return False

    async def _elsewhere(self, organization: Organization, member: Account) -> bool:
        try:
            of = await self.directory.organizations_of(member.id)
        except UserNotFound:
            return False  # deleted meanwhile
        if organization.id not in {each.id for each in of}:
            raise ErasureRefused("the identity provider does not list this organization among its member's")
        return len(of) > 1


async def preview_erasure(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    *,
    stores: Sequence[ErasedStore],
    workflows: TenantWorkflows,
    allowed: Sequence[str],
) -> ErasurePreview:
    """What the tenant holds, and every reason why its erasure may not begin now. It changes nothing. `allowed` are the
    kinds of workflow that go on while a tenant is closed. Raises TenantNotFound."""
    tenant, closing, erasure = await tenant_state(unit_of_work, context)
    async with unit_of_work.transaction(context) as connection:
        rows, kept = await erasures_table.count_rows(connection)
    held: dict[str, Held] = {"postgresql": rows | kept}
    found: list[str] = []
    if tenant.status != "closing" or closing is None:
        found.append(f"the tenant is {tenant.status}, not closed")
    elif closing.erase_after > datetime.now(UTC):
        found.append(f"the waiting period ends at {closing.erase_after:%Y-%m-%d %H:%M} UTC")
    if kept.get(HOLDS):
        found.append("the tenant is on hold")
    for store in stores:
        try:
            found += await store.refusals()
            held[store.name] = await store.held()
        except Exception as error:  # noqa: BLE001 - whatever it is, the answer is missing
            found.append(f"{store.name} could not be checked: {_said(error)}")
    try:
        found += _in_the_way(await workflows.open(), allowed)
    except Exception as error:  # noqa: BLE001
        found.append(f"the workflows could not be checked: {_said(error)}")
    return ErasurePreview(tenant, closing, erasure, held, tuple(found))


async def erase_tenant(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    *,
    slug: str,
    reference: str,
    closing_id: UUID,
    actor: Actor,
    stores: Sequence[ErasedStore],
    workflows: TenantWorkflows,
    allowed: Sequence[str],
) -> Erased:
    """Erase the context's tenant for good, or go on with an erasure that stopped, or look again for what was written
    since. `slug`, `reference` and `closing_id` must all be those of the closing the tenant is in; the preview prints
    the last one. `stores` go in their order, before PostgreSQL.

    Raises TenantNotFound, or ErasureRefused before anything changed; after it began, ErasureRefused says that a hold
    stopped it or that something is still being written. Any error leaves the tenant closed: run it again."""
    tenant, closing, erasure = await tenant_state(unit_of_work, context)
    if tenant.status == "erased":
        raise ErasureRefused("the tenant is erased, and its certificate was issued")
    if the_closing(tenant, closing, slug, reference).id != closing_id:
        raise ErasureRefused("the closing is not the one this tenant is in")
    if erasure is None:
        held = await _checked(stores, workflows, allowed)
        async with unit_of_work.transaction(context) as connection:
            await erasures_table.begin(
                connection, closing_id, slug=slug, reference=reference, held=held, clock=datetime.now(UTC)
            )
            await record(
                connection,
                context.tenant_id,
                actor,
                "tenant.erasure_begun",
                target=("tenant", context.tenant_id),
                details={"closing_id": str(closing_id), "reference": reference},
            )

    async def before_each() -> None:
        async with unit_of_work.transaction(context) as connection:
            await erasures_table.go_on(connection, found=True, clock=datetime.now(UTC))

    async with unit_of_work.transaction(context) as connection:  # a hold stops it before anything
        await erasures_table.go_on(connection, found=False, clock=datetime.now(UTC))
    now = {"workflows": await workflows.terminate()}
    for store in stores:
        now[store.name] = await store.erase(before_each)
    now["postgresql"] = await _erase_rows(unit_of_work, context)
    return await _look(unit_of_work, context, actor, stores, workflows, {name: n for name, n in now.items() if n})


async def _checked(
    stores: Sequence[ErasedStore], workflows: TenantWorkflows, allowed: Sequence[str]
) -> dict[str, Held]:
    """What the stores hold, once nothing is in the way. An error of one is not caught: nothing has begun."""
    found = [reason for store in stores for reason in await store.refusals()]
    found += _in_the_way(await workflows.open(), allowed)
    if found:
        raise ErasureRefused("; ".join(found))
    return {store.name: await store.held() for store in stores}


async def _erase_rows(unit_of_work: UnitOfWork, context: TenantContext) -> int:
    erased = 0
    while True:
        async with unit_of_work.transaction(context) as connection:
            rows = await erasures_table.erase_batch(connection, clock=datetime.now(UTC))
        if not rows:
            return erased
        erased += rows


async def _look(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    actor: Actor,
    stores: Sequence[ErasedStore],
    workflows: TenantWorkflows,
    now: Mapping[str, int],
) -> Erased:
    """Look at every store again, and record that nothing is left."""
    await nothing_held(stores, workflows)
    async with unit_of_work.transaction(context) as connection:
        before = await erasures_table.select_erasure(connection, context.tenant_id)
        await erasures_table.end_look(connection, clock=datetime.now(UTC))
        after = await erasures_table.select_erasure(connection, context.tenant_id)
        assert before is not None and after is not None, "it began"
        if before.erased_at is None:  # the first time, or after something was found
            await record(
                connection,
                context.tenant_id,
                actor,
                "tenant.erased",
                target=("tenant", context.tenant_id),
                details=dict(now),
            )
    return Erased(after, now)


async def nothing_held(stores: Sequence[ErasedStore], workflows: TenantWorkflows) -> None:
    """Refuse when a store has something of the tenant, or a workflow of it is open."""
    for store in stores:
        if something(await store.held()):
            raise ErasureRefused(f"{store.name} has something of the tenant again: run tenant-erase again")
    if await workflows.open():
        raise ErasureRefused("a workflow of the tenant was started meanwhile: run tenant-erase again")


async def tenant_state(
    unit_of_work: UnitOfWork, context: TenantContext
) -> tuple[Tenant, Closing | None, Erasure | None]:
    async with unit_of_work.transaction(context) as connection:
        tenant = await select_tenant(connection, context.tenant_id)
        if tenant is None:
            raise TenantNotFound("there is no such tenant")
        closing = await last_closing(connection, context.tenant_id)
        return tenant, closing, await erasures_table.select_erasure(connection, context.tenant_id)


def the_closing(tenant: Tenant, closing: Closing | None, slug: str, reference: str) -> Closing:
    """The closing the tenant is in, when the slug and the reference are its. The database checks it again when the
    erasure begins; this also holds when it goes on."""
    if closing is None or closing.reopened_at is not None:
        raise ErasureRefused("the tenant is not closed")
    if (tenant.slug, closing.reference) != (slug, reference):
        raise ErasureRefused("the slug and the reference are not both this tenant's")
    return closing


def _in_the_way(kinds: Sequence[str], allowed: Sequence[str]) -> list[str]:
    return [f"a workflow is still open: {kind}" for kind in sorted(set(kinds) - set(allowed))]


def _said(error: Exception) -> str:
    return f"{type(error).__name__}: {error}"


async def known_users(unit_of_work: UnitOfWork, context: TenantContext) -> list[UUID]:
    """The users that the tenant's audit log and list of members name, those who left it too."""
    async with unit_of_work.transaction(context) as connection:
        return await erasures_table.known_users(connection)
