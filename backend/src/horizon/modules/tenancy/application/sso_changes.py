"""Making a tenant's domains and connection in the identity provider: the identity worker's side (issue #37, ADR-0032).

One run makes all that the tenant's rows ask for, under a lock on the tenant's connection, and can be repeated: domains
to check or to remove, then the connection. The tenant is the verified grant's, and the connection's alias is the alias
of that tenant's organization, so a change never reaches another tenant's.

A connection is on only with a proven domain and with a tenant admin who has a Horizon account (`tenant_admins`).
"""

from __future__ import annotations

import asyncio
import contextlib
import secrets
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from itertools import batched
from typing import Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.codec import TenantKeys
from horizon.modules.audit.api import Actor, record
from horizon.modules.tenancy.application.organizations import Organization
from horizon.modules.tenancy.application.scim_access import ScimDirectory
from horizon.modules.tenancy.application.sso_outsiders import OutsiderDirectory, proven_domains
from horizon.modules.tenancy.application.tenant_admins import has_admin
from horizon.modules.tenancy.domain.errors import (
    IdentityProviderUnavailable,
    SsoDomainRequired,
    SsoDomainTaken,
    SsoNeedsLocalAdmin,
    SsoProviderFixed,
    TenancyError,
    TenantNotFound,
    UserNotFound,
)
from horizon.modules.tenancy.domain.sso import (
    Connection,
    Domain,
    DomainState,
    Endpoints,
    Federation,
    ProviderSettings,
    SsoStatus,
    endpoints_of,
    federation_of,
)
from horizon.modules.tenancy.infrastructure import scim_table, sso_table
from horizon.modules.tenancy.infrastructure.member_lock import lock_admins, lock_sso
from horizon.modules.tenancy.infrastructure.sso_secrets import unseal

NOT_PROVEN = "sso_domain_not_proven"
NOT_MADE = "change_not_made"  # the code of a change that no attempt could make; the log says why
IDLE_SECONDS = 9 * 60  # longer than an attempt, so the server never ends the transaction, and its lock, in between
_AT_ONCE = 8

LookUp = Callable[[str], Awaitable[frozenset[str]]]  # the TXT records of a name; empty when there are none


class SsoDirectory(OutsiderDirectory, ScimDirectory, Protocol):
    """The identity provider's organizations and its connections to tenants' own providers."""

    @property
    def entity_id(self) -> str: ...

    async def federation_source(self, alias: str) -> tuple[str, ...] | None: ...

    async def has_role_rules(self, alias: str) -> bool:
        """Whether the connection has rules that give and take roles."""
        ...

    async def switch_off(self, alias: str) -> None:
        """Nobody signs in through the connection from now on; none is no error."""
        ...

    async def put_federation(self, organization_id: str, wanted: Federation) -> None: ...

    async def disable_user(self, user_id: UUID) -> None:
        """Raises `UserNotFound`."""
        ...


@dataclass(frozen=True, slots=True)
class SsoWorker:
    unit_of_work: UnitOfWork
    directory: SsoDirectory
    look_up: LookUp
    keys: TenantKeys
    endpoints: Callable[[ProviderSettings], Endpoints] = endpoints_of

    async def apply(self, context: TenantContext, *, actor: Actor) -> None:
        """Make what is asked for. A refusal is recorded with its code. Raises `TenantNotFound`, or
        `IdentityProviderUnavailable`, which a retry can get past."""
        organization = await self.directory.organization_of_tenant(context.tenant_id)
        if organization is None:
            raise TenantNotFound("no organization names this tenant")
        async with self.unit_of_work.transaction(context) as connection:
            asked = await sso_table.all_domains(connection)
        for domain in asked:  # each in its own transaction: what was made for one stays when the next fails
            if domain.state is DomainState.REMOVING:
                await self._remove(context, organization, domain, actor)
            elif domain.state is DomainState.CHECKING:
                published = domain.record_value in await self.look_up(domain.record_name)
                await self._decide(context, organization, domain, actor, published=published)
        async with self.unit_of_work.transaction(context) as connection:
            await lock_sso(connection, context.tenant_id, idle_seconds=IDLE_SECONDS)
            wanted = await sso_table.get_connection(connection)
            if wanted is None or wanted.status is not SsoStatus.RUNNING:
                return
            try:
                await self._connect(connection, context, organization, wanted, actor)
            except IdentityProviderUnavailable:
                raise
            except TenancyError as error:  # decided before the connection was changed there, but for switching it off
                await sso_table.finish_connection(connection, wanted.version, error_code=error.code)

    async def give_up(self, context: TenantContext) -> None:
        """Say that what is still asked for was not made. A domain to remove stays so: asking again goes on with it."""
        async with self.unit_of_work.transaction(context) as connection:
            for domain in await sso_table.all_domains(connection):
                if domain.state is DomainState.CHECKING:
                    await sso_table.set_domain(connection, domain, DomainState.PENDING, error_code=NOT_MADE)
                elif domain.state is DomainState.REMOVING:
                    await sso_table.set_domain(connection, domain, DomainState.REMOVING, error_code=NOT_MADE)
            wanted = await sso_table.get_connection(connection)
            if wanted is not None and wanted.status is SsoStatus.RUNNING:
                await sso_table.finish_connection(connection, wanted.version, error_code=NOT_MADE)

    # ---- domains ------------------------------------------------------------------------------------------- #

    async def _decide(
        self, context: TenantContext, organization: Organization, domain: Domain, actor: Actor, *, published: bool
    ) -> None:
        async with self.unit_of_work.transaction(context) as connection:
            await lock_sso(connection, context.tenant_id, idle_seconds=IDLE_SECONDS)
            if not published:
                await sso_table.set_domain(connection, domain, DomainState.PENDING, error_code=NOT_PROVEN)
                return
            names = await proven_domains(connection) | {domain.name}
            try:
                await self.directory.set_domains(organization.id, names)
            except SsoDomainTaken as error:
                await sso_table.set_domain(connection, domain, DomainState.PENDING, error_code=error.code)
                return
            await self.directory.limit_to(organization.alias, names)
            # Its removal may be asked for by now: then the workflow of that request takes it out of Keycloak again.
            if await sso_table.set_domain(connection, domain, DomainState.PROVEN):
                target = ("sso_domain", domain.id)
                await record(connection, context.tenant_id, actor, "sso.domain_verified", target=target)

    async def _remove(self, context: TenantContext, organization: Organization, domain: Domain, actor: Actor) -> None:
        async with self.unit_of_work.transaction(context) as connection:
            await lock_sso(connection, context.tenant_id, idle_seconds=IDLE_SECONDS)
            if domain.id not in {each.id for each in await sso_table.all_domains(connection)}:
                return  # another workflow removed it meanwhile
            names = await proven_domains(connection)
            await self.directory.limit_to(organization.alias, names)
            await self.directory.set_domains(organization.id, names)
            # Keycloak looks at the domain at a first sign-in only, and not at all over SAML.
            accounts = await self.directory.came_through(organization.alias)
            theirs = [each.id for each in accounts if each.is_of(domain.name)]
            await scim_table.clear_marks(connection, [str(each) for each in theirs])  # SCIM lets none of them back in
            await self._each(theirs, self._disable)
            await sso_table.delete_domain(connection, domain.id)
            target = ("sso_domain", domain.id)
            details = {"accounts_disabled": len(theirs)}
            await record(connection, context.tenant_id, actor, "sso.domain_removed", target=target, details=details)

    async def _disable(self, user_id: UUID) -> None:
        await self.directory.disable_user(user_id)
        await self.directory.end_sessions(user_id)

    # ---- the connection ------------------------------------------------------------------------------------- #

    async def _connect(
        self,
        connection: AsyncConnection,
        context: TenantContext,
        organization: Organization,
        wanted: Connection,
        actor: Actor,
    ) -> None:
        if not wanted.enabled:  # before anything that can fail
            await self.directory.switch_off(organization.alias)
        names = await proven_domains(connection)
        if wanted.enabled:
            if not names:
                raise SsoDomainRequired("no domain is proven")
            await lock_admins(connection, context.tenant_id, idle_seconds=IDLE_SECONDS)
            if not await has_admin(connection, organization.id, directory=self.directory):
                raise SsoNeedsLocalAdmin("no tenant admin has a Horizon account")
        sealed = await sso_table.waiting_secret(connection)
        federation = federation_of(
            organization.alias,
            wanted,
            sorted(names),
            our_entity_id=self.directory.entity_id,
            secret=None if sealed is None else await unseal(self.keys, context, sealed),
            unmatched=lambda: secrets.token_hex(32),
            endpoints=self.endpoints,
        )
        source = await self.directory.federation_source(organization.alias)
        if source not in (None, federation.source) and await self.directory.came_through(organization.alias, at_most=1):
            raise SsoProviderFixed("people signed in through the connection that there is")
        if not wanted.pairs and await self.directory.has_role_rules(organization.alias):
            # Keycloak leaves a role alone once no rule names it, so what the groups gave goes first. Off meanwhile, so
            # that nobody gets it back at a sign-in, and the rules stay until it is done: a retry finds them.
            await self.directory.switch_off(organization.alias)
            await self._each(await self._came_through(organization.alias), self._without_roles)
        await self.directory.put_federation(organization.id, federation)
        if wanted.sign_out:
            await self._each(await self._came_through(organization.alias), self.directory.end_sessions)
        await sso_table.finish_connection(connection, wanted.version, error_code=None)
        await record(
            connection,
            context.tenant_id,
            actor,
            "sso.connection_changed",
            target=("sso_connection", context.tenant_id),
            details={
                "version": wanted.version,
                "provider": wanted.settings.provider.value,
                "enabled": int(federation.enabled),
                "pairs": len(wanted.pairs),
                "roles": ",".join(sorted({pair.role for pair in wanted.pairs})),
            },
        )

    async def _came_through(self, alias: str) -> list[UUID]:
        return [each.id for each in await self.directory.came_through(alias)]

    async def _without_roles(self, user_id: UUID) -> None:
        held = await self.directory.roles_of(user_id)
        if held:
            await self.directory.revoke_roles(user_id, held)

    async def _each(self, users: Sequence[UUID], change: Callable[[UUID], Awaitable[None]]) -> None:
        async def one(user_id: UUID) -> None:
            with contextlib.suppress(UserNotFound):  # deleted meanwhile
                await change(user_id)

        for some in batched(users, _AT_ONCE):
            await asyncio.gather(*(one(user_id) for user_id in some))
