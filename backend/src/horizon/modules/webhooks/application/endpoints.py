"""A tenant's webhook endpoints: made, listed, deleted, their secret rotated, switched on again. Every change and its
audit event are one transaction. The audit has the host of a URL and not the rest, which may carry a token."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from uuid import UUID

from horizon.core.http.pagination import PageParams
from horizon.core.ids import uuid7
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.webhooks.domain.errors import WebhookLimitReached, WebhookNotFound
from horizon.modules.webhooks.domain.signature import new_secret
from horizon.modules.webhooks.domain.targets import checked_url, host_of
from horizon.modules.webhooks.domain.webhooks import MAX_ENDPOINTS, Delivery, Endpoint, EventType
from horizon.modules.webhooks.infrastructure import tables
from horizon.modules.webhooks.infrastructure.secret_box import SecretBox

TARGET = "webhook"  # the audit target's type


@dataclass(frozen=True, slots=True)
class NewEndpoint:
    """What making an endpoint returns, once: the secret cannot be read again."""

    endpoint: Endpoint
    secret: str = field(repr=False)


async def create_endpoint(
    unit_of_work: UnitOfWork,
    box: SecretBox,
    context: TenantContext,
    *,
    url: str,
    events: Iterable[EventType],
    actor: Actor,
) -> NewEndpoint:
    """Raises InvalidWebhookUrl or WebhookLimitReached."""
    url, chosen = checked_url(url), sorted(set(events))
    endpoint_id, secret = uuid7(), new_secret()
    sealed = await box.seal(context, endpoint_id, secret)
    async with unit_of_work.transaction(context) as connection:
        await tables.lock_endpoints(connection, context.tenant_id)
        if await tables.count_endpoints(connection) >= MAX_ENDPOINTS:
            raise WebhookLimitReached(f"a tenant has at most {MAX_ENDPOINTS} webhooks: delete one first")
        made = await tables.insert_endpoint(
            connection,
            context.tenant_id,
            endpoint_id,
            url=url,
            events=chosen,
            secret=sealed,
            created_by=actor.id,
        )
        details = {"host": host_of(url), "events": " ".join(chosen)}
        target = (TARGET, endpoint_id)
        await record(connection, context.tenant_id, actor, "webhook.created", target=target, details=details)
    return NewEndpoint(made, secret)


async def get_endpoint(unit_of_work: UnitOfWork, context: TenantContext, endpoint_id: UUID) -> Endpoint:
    async with unit_of_work.transaction(context) as connection:
        found = await tables.get_endpoint(connection, endpoint_id)
    if found is None:
        raise WebhookNotFound("no webhook has this id")
    return found


async def list_endpoints(
    unit_of_work: UnitOfWork, context: TenantContext, page: PageParams
) -> tuple[list[Endpoint], str | None]:
    async with unit_of_work.transaction(context) as connection:
        return await tables.list_endpoints(connection, page)


async def delete_endpoint(unit_of_work: UnitOfWork, context: TenantContext, endpoint_id: UUID, *, actor: Actor) -> None:
    """Delete the endpoint with its log. An attempt that is on its way still arrives. Raises WebhookNotFound."""
    async with unit_of_work.transaction(context) as connection:
        url = await tables.delete_endpoint(connection, endpoint_id)
        if url is None:
            raise WebhookNotFound("no webhook has this id")
        details = {"host": host_of(url)}
        target = (TARGET, endpoint_id)
        await record(connection, context.tenant_id, actor, "webhook.deleted", target=target, details=details)


async def rotate_secret(
    unit_of_work: UnitOfWork, box: SecretBox, context: TenantContext, endpoint_id: UUID, *, actor: Actor
) -> str:
    """A new secret, returned this once. The one it replaces signs too for `SECRET_OVERLAP`, and one replaced before
    that signs no more. Raises WebhookNotFound."""
    secret = new_secret()
    sealed = await box.seal(context, endpoint_id, secret)
    async with unit_of_work.transaction(context) as connection:
        if not await tables.replace_secret(connection, endpoint_id, sealed):
            raise WebhookNotFound("no webhook has this id")
        await record(connection, context.tenant_id, actor, "webhook.secret_rotated", target=(TARGET, endpoint_id))
    return secret


async def enable_endpoint(
    unit_of_work: UnitOfWork, context: TenantContext, endpoint_id: UUID, *, actor: Actor
) -> Endpoint:
    """Switch the endpoint on again. One that is on stays as it is, and nothing is recorded. Raises WebhookNotFound."""
    async with unit_of_work.transaction(context) as connection:
        if await tables.enable(connection, endpoint_id):
            await record(connection, context.tenant_id, actor, "webhook.enabled", target=(TARGET, endpoint_id))
        found = await tables.get_endpoint(connection, endpoint_id)
    if found is None:
        raise WebhookNotFound("no webhook has this id")
    return found


async def list_deliveries(
    unit_of_work: UnitOfWork, context: TenantContext, page: PageParams, *, endpoint_id: UUID | None
) -> tuple[list[Delivery], str | None]:
    """The log, the newest first; empty for an endpoint the tenant does not have."""
    async with unit_of_work.transaction(context) as connection:
        return await tables.list_deliveries(connection, page, endpoint_id=endpoint_id)
