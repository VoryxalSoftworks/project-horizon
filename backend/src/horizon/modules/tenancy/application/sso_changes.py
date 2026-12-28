"""Making a tenant's domains and connection in the identity provider: the identity worker's side (issue #37, ADR-0032).

One run makes all that the tenant's rows ask for, under a lock on the tenant's connection, and can be repeated: domains
to check or to remove, then the connection. The tenant is the verified grant's, and the connection's alias is the alias
of that tenant's organization, so a change never reaches another tenant's.

A connection is on only with a proven domain and with a tenant admin who has a Horizon account (`tenant_admins`).
"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Awaitable, Callable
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
from horizon.modules.tenancy.application.sso_outsiders import OutsiderDirectory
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
from horizon.modules.tenancy.infrastructure import sso_table
from horizon.modules.tenancy.infrastructure.member_lock import lock_admins, lock_sso
from horizon.modules.tenancy.infrastructure.sso_secrets import unseal

NOT_PROVEN = "sso_domain_not_proven"
NOT_MADE = "change_not_made"  # the code of a change that no attempt could make; the log says why
IDLE_SECONDS = 9 * 60  # longer than an attempt, so the server never ends the transaction, and its lock, in between
_AT_ONCE = 8

LookUp = Callable[[str], Awaitable[frozenset[str]]]  # the TXT records of a name; empty when there are none


class SsoDirectory(OutsiderDirectory, Protocol):
    """The identity provider's organizations and its connections to tenants' own providers."""

    @property
    def entity_id(self) -> str: ...

    async def set_domains(self, organization_id: str, names: frozenset[str]) -> None:
        """Raises `SsoDomainTaken`."""
        ...

    async def federation_source(self, alias: str) -> tuple[str, ...] | None: ...

    async def is_enabled(self, alias: str) -> bool: ...

    async def put_federation(self, organization_id: str, wanted: Federation) -> bool:
        """True when the rules for roles changed."""
        ...

    async def limit_to(self, alias: str, names: frozenset[str]) -> None: ...


@dataclass(frozen=True, slots=True)
class SsoWorker:
    unit_of_work: UnitOfWork
    directory: SsoDirectory
    look_up: LookUp
    keys: TenantKeys
    endpoints: Callable[[ProviderSettings], Endpoints] = endpoints_of

    async def apply(self, context: TenantContext, *, actor: Actor, again: bool = False) -> None:
        """Make what is asked for. A refusal is recorded with its code. `again`: an earlier attempt may have made
        part of it. Raises `TenantNotFound`, or `IdentityProviderUnavailable`, which a retry can get past."""
        organization = await self.directory.organization_of_tenant(context.tenant_id)
        if organization is None:
            raise TenantNotFound("no organization names this tenant")
        async with self.unit_of_work.transaction(context) as connection:
            checking = [each for each in await sso_table.all_domains(connection) if each.state is DomainState.CHECKING]
        published = {each.id: each.record_value in await self.look_up(each.record_name) for each in checking}
        async with self.unit_of_work.transaction(context) as connection:
            await lock_sso(connection, context.tenant_id, idle_seconds=IDLE_SECONDS)
            for domain in await sso_table.all_domains(connection):
                if domain.state is DomainState.REMOVING:
                    await self._remove(connection, context, organization, domain, actor)
                elif domain.state is DomainState.CHECKING and domain.id in published:
                    await self._decide(connection, context, organization, domain, actor, published=published[domain.id])
        async with self.unit_of_work.transaction(context) as connection:
            await lock_sso(connection, context.tenant_id, idle_seconds=IDLE_SECONDS)
            wanted = await sso_table.get_connection(connection)
            if wanted is None or wanted.status is not SsoStatus.RUNNING:
                return
            try:
                await self._connect(connection, context, organization, wanted, actor, again=again)
            except IdentityProviderUnavailable:
                raise
            except TenancyError as error:  # decided before anything was written there
                await sso_table.finish_connection(connection, wanted.version, error_code=error.code)

    async def give_up(self, context: TenantContext) -> None:
        """Say that what is still asked for was not made."""
        async with self.unit_of_work.transaction(context) as connection:
            for domain in await sso_table.all_domains(connection):
                if domain.state is DomainState.CHECKING:
                    await sso_table.set_domain(connection, domain.id, DomainState.PENDING, error_code=NOT_MADE)
            wanted = await sso_table.get_connection(connection)
            if wanted is not None and wanted.status is SsoStatus.RUNNING:
                await sso_table.finish_connection(connection, wanted.version, error_code=NOT_MADE)

    # ---- domains ------------------------------------------------------------------------------------------- #

    async def _decide(
        self,
        connection: AsyncConnection,
        context: TenantContext,
        organization: Organization,
        domain: Domain,
        actor: Actor,
        *,
        published: bool,
    ) -> None:
        if not published:
            await sso_table.set_domain(connection, domain.id, DomainState.PENDING, error_code=NOT_PROVEN)
            return
        names = await _proven(connection) | {domain.name}
        try:
            await self.directory.set_domains(organization.id, names)
        except SsoDomainTaken as error:
            await sso_table.set_domain(connection, domain.id, DomainState.PENDING, error_code=error.code)
            return
        await self.directory.limit_to(organization.alias, names)
        await sso_table.set_domain(connection, domain.id, DomainState.PROVEN)
        await record(connection, context.tenant_id, actor, "sso.domain_verified", target=("sso_domain", domain.id))

    async def _remove(
        self,
        connection: AsyncConnection,
        context: TenantContext,
        organization: Organization,
        domain: Domain,
        actor: Actor,
    ) -> None:
        names = await _proven(connection) - {domain.name}
        await self.directory.limit_to(organization.alias, names)  # first: nobody of it signs in from here on
        await self.directory.set_domains(organization.id, names)
        await sso_table.delete_domain(connection, domain.id)
        await record(connection, context.tenant_id, actor, "sso.domain_removed", target=("sso_domain", domain.id))

    # ---- the connection ------------------------------------------------------------------------------------- #

    async def _connect(
        self,
        connection: AsyncConnection,
        context: TenantContext,
        organization: Organization,
        wanted: Connection,
        actor: Actor,
        *,
        again: bool,
    ) -> None:
        names = await _proven(connection)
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
        was_on = await self.directory.is_enabled(organization.alias)
        rules_changed = await self.directory.put_federation(organization.id, federation)
        if source is not None and (again or rules_changed or (was_on and not federation.enabled)):
            await self._end_sessions(organization.alias)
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

    async def _end_sessions(self, alias: str) -> None:
        """Everybody who came through the connection signs in again."""

        async def one(account_id: UUID) -> None:
            try:
                await self.directory.end_sessions(account_id)
            except UserNotFound:
                pass  # deleted meanwhile

        for some in batched(await self.directory.came_through(alias), _AT_ONCE):
            await asyncio.gather(*(one(each.id) for each in some))


async def _proven(connection: AsyncConnection) -> frozenset[str]:
    return frozenset(each.name for each in await sso_table.all_domains(connection) if each.state is DomainState.PROVEN)
