"""What a tenant admin asks of the tenant's sign-in: the API's side (issue #37, ADR-0032).

The API holds no credential of Keycloak. It checks what the tenant's own tables can tell, writes what is asked for and
starts a workflow; the identity worker makes it (`sso_changes`) and checks again."""

from __future__ import annotations

import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.errors import PreconditionFailed
from horizon.core.http.preconditions import Precondition
from horizon.core.ids import uuid7
from horizon.core.schedules import put_due
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.codec import TenantKeys
from horizon.modules.audit.api import Actor, record
from horizon.modules.tenancy.application.tenants import get_tenant
from horizon.modules.tenancy.domain.errors import (
    SsoDomainInUse,
    SsoDomainLimit,
    SsoDomainNotFound,
    SsoDomainRequired,
    SsoSecretRequired,
)
from horizon.modules.tenancy.domain.sso import (
    MAX_DOMAINS,
    Connection,
    Domain,
    DomainState,
    GroupRole,
    Provider,
    ProviderSettings,
    check_settings,
)
from horizon.modules.tenancy.domain.sso_reminders import REMINDER_ITEM, REMINDER_KIND
from horizon.modules.tenancy.infrastructure import sso_table
from horizon.modules.tenancy.infrastructure.member_lock import lock_sso_request
from horizon.modules.tenancy.infrastructure.sso_secrets import seal

StartSso = Callable[[TenantContext], Awaitable[None]]  # starts making what the tenant's rows ask for


@dataclass(frozen=True, slots=True)
class Sso:
    slug: str
    domains: list[Domain]
    connection: Connection | None

    @property
    def tag(self) -> str:
        """The version of the connection."""
        return str(_version(self.connection))


def _version(connection: Connection | None) -> int:
    return 0 if connection is None else connection.version


async def read_sso(unit_of_work: UnitOfWork, context: TenantContext) -> Sso:
    tenant = await get_tenant(unit_of_work, context)
    async with unit_of_work.transaction(context) as connection:
        return Sso(tenant.slug, await sso_table.all_domains(connection), await sso_table.get_connection(connection))


async def add_domain(unit_of_work: UnitOfWork, context: TenantContext, name: str, *, actor: Actor) -> Domain:
    """Add a domain, not proven yet, with the DNS record that will prove it. Raises `SsoDomainLimit`."""
    domain = Domain(uuid7(), name, secrets.token_hex(16), DomainState.PENDING, None, datetime.now(UTC))
    try:
        async with unit_of_work.transaction(context) as connection:
            await lock_sso_request(connection, context.tenant_id)
            if len(await sso_table.all_domains(connection)) >= MAX_DOMAINS:
                raise SsoDomainLimit(f"a tenant has at most {MAX_DOMAINS} domains")
            await sso_table.insert_domain(connection, context.tenant_id, domain)
            await record(connection, context.tenant_id, actor, "sso.domain_added", target=("sso_domain", domain.id))
    except IntegrityError:
        raise SsoDomainLimit("the tenant has this domain already") from None
    return domain


async def verify_domain(unit_of_work: UnitOfWork, start: StartSso, context: TenantContext, domain_id: UUID) -> Domain:
    """Ask for the DNS record to be looked up. A proven domain stays as it is. Raises `SsoDomainNotFound`."""
    async with unit_of_work.transaction(context) as connection:
        await lock_sso_request(connection, context.tenant_id)
        domain = await _domain(connection, domain_id)
        if domain.state in (DomainState.PENDING, DomainState.CHECKING):
            await sso_table.set_domain(connection, domain, DomainState.CHECKING)
            domain = await _domain(connection, domain_id)
    if domain.state is DomainState.CHECKING:
        await start(context)
    return domain


async def remove_domain(
    unit_of_work: UnitOfWork, start: StartSso, context: TenantContext, domain_id: UUID, *, actor: Actor
) -> None:
    """Ask for a domain to go. Raises `SsoDomainNotFound`, or `SsoDomainInUse` for the last proven one of a connection
    that is on."""
    async with unit_of_work.transaction(context) as connection:
        await lock_sso_request(connection, context.tenant_id)
        domain = await _domain(connection, domain_id)
        current = await sso_table.get_connection(connection)
        proven = {each.id for each in await sso_table.all_domains(connection) if each.state is DomainState.PROVEN}
        if current is not None and current.enabled and proven == {domain_id}:
            raise SsoDomainInUse("switch the connection off first: this is its last proven domain")
        while not await sso_table.set_domain(connection, domain, DomainState.REMOVING):  # the worker wrote it meanwhile
            domain = await _domain(connection, domain_id)
        if domain.state is not DomainState.REMOVING:
            target = ("sso_domain", domain_id)
            await record(connection, context.tenant_id, actor, "sso.domain_removal_requested", target=target)
    await start(context)


async def request_connection(
    unit_of_work: UnitOfWork,
    keys: TenantKeys,
    start: StartSso,
    context: TenantContext,
    *,
    settings: ProviderSettings,
    pairs: tuple[GroupRole, ...],
    enabled: bool,
    secret: str | None,
    secret_ends_on: date | None,
    expected: Precondition,
    actor: Actor,
) -> None:
    """Ask for the connection to be exactly this. Raises `InvalidSsoSettings`, `SsoSecretRequired`,
    `SsoDomainRequired` or `PreconditionFailed`."""
    check_settings(settings, pairs, datetime.now(UTC), enabled=enabled)
    sealed = None if secret is None else await seal(keys, context, secret)
    async with unit_of_work.transaction(context) as connection:
        await lock_sso_request(connection, context.tenant_id)
        current = await sso_table.get_connection(connection)
        version = _version(current)
        expected.check(str(version))
        if (
            sealed is None
            and settings.provider is not Provider.SAML
            and (current is None or _application(current.settings) != _application(settings))
        ):
            raise SsoSecretRequired("send the client secret of this application")
        domains = await sso_table.all_domains(connection)
        if enabled and not any(each.state is DomainState.PROVEN for each in domains):
            raise SsoDomainRequired("prove a domain before the connection is switched on")
        written = await sso_table.put_connection(
            connection,
            context.tenant_id,
            settings,
            pairs,
            enabled=enabled,
            secret_ends_on=secret_ends_on,
            secret=sealed,
            sign_out=_signs_out(current, pairs, enabled=enabled),
            version=version + 1,
        )
        if not written:
            raise PreconditionFailed("the connection changed meanwhile: read it again")
        # The scheduler looks at once for what ends, and says when to look again.
        await put_due(connection, context.tenant_id, REMINDER_KIND, REMINDER_ITEM, datetime.now(UTC))
        details: dict[str, str | int | None] = {"version": version + 1, "provider": settings.provider.value}
        details |= {"enabled": int(enabled), "pairs": len(pairs), "secret": "new" if secret else "same"}
        target = ("sso_connection", context.tenant_id)
        await record(connection, context.tenant_id, actor, "sso.connection_requested", target=target, details=details)
    await start(context)


def _signs_out(current: Connection | None, pairs: tuple[GroupRole, ...], *, enabled: bool) -> bool:
    """Whether everybody who came through the connection is to sign in again. An earlier change that has yet to sign
    them out counts too, however it ended."""
    if current is None:
        return False
    return current.sign_out or set(current.pairs) != set(pairs) or (current.enabled and not enabled)


def _application(settings: ProviderSettings) -> tuple[object, ...]:
    """What a client secret belongs to."""
    return settings.provider, settings.directory_id, settings.host, settings.client_id


async def _domain(connection: AsyncConnection, domain_id: UUID) -> Domain:
    found = next((each for each in await sso_table.all_domains(connection) if each.id == domain_id), None)
    if found is None:
        raise SsoDomainNotFound("no such domain")
    return found
