"""HTTP routes of the webhooks module (issue #133): a tenant admin makes, lists and deletes the endpoints that get the
tenant's events, rotates their secrets, and reads the log of deliveries."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from horizon.core.auditing import audited
from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.data_scope import no_planning_data
from horizon.core.http.idempotency import not_idempotent
from horizon.core.http.identity import Identity
from horizon.core.http.pagination import CursorPage, PageParams, page_params
from horizon.core.http.permissions import require_permission
from horizon.core.http.resources import Database
from horizon.core.permissions import Permission
from horizon.core.workflows.codec import TenantKeys
from horizon.modules.audit.api import Caller
from horizon.modules.webhooks.application import endpoints
from horizon.modules.webhooks.domain.errors import (
    InvalidWebhookUrl,
    WebhookLimitReached,
    WebhookNotFound,
    WebhooksUnavailable,
)
from horizon.modules.webhooks.domain.targets import MAX_URL
from horizon.modules.webhooks.domain.webhooks import (
    SECRET_OVERLAP,
    Delivery,
    DeliveryStatus,
    Endpoint,
    EventType,
)
from horizon.modules.webhooks.infrastructure.secret_box import SecretBox

router = api_router(tags=["webhooks"], dependencies=[Depends(no_planning_data("where events are sent, with ids only"))])

MANAGE = Depends(require_permission(Permission.CONNECTORS_MANAGE))
OVERLAP_HOURS = int(SECRET_OVERLAP.total_seconds()) // 3600
NO_STORE = {"Cache-Control": "no-store"}


@raises(WebhooksUnavailable)
def _secret_box(request: Request) -> SecretBox:
    keys = getattr(request.app.state, "tenant_keys", None)
    if not isinstance(keys, TenantKeys):
        raise WebhooksUnavailable("no key service is configured to protect signing secrets")
    return SecretBox(keys)


Box = Annotated[SecretBox, Depends(_secret_box)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class WebhookIn(_Model):
    url: str = Field(
        min_length=1,
        max_length=MAX_URL,
        description="An `https://` address on port 443 with a public DNS name, without user, password or fragment",
    )
    events: list[EventType] = Field(min_length=1, max_length=len(EventType), description="The events it gets")

    @field_validator("events")
    @classmethod
    def _each_event_once(cls, value: list[EventType]) -> list[EventType]:
        if len(set(value)) != len(value):
            raise ValueError("name each event once")
        return value


class WebhookOut(_Model):
    id: UUID
    url: str
    events: list[EventType]
    created_by: str = Field(description="The id of the user who made it")
    created_at: datetime
    failing_since: datetime | None = Field(description="The first failure since the last success; null while it works")
    disabled_at: datetime | None = Field(
        description="When it was switched off because it kept failing; null while it is on"
    )

    @classmethod
    def of(cls, endpoint: Endpoint) -> WebhookOut:
        return cls(
            id=endpoint.id,
            url=endpoint.url,
            events=list(endpoint.events),
            created_by=endpoint.created_by,
            created_at=endpoint.created_at,
            failing_since=endpoint.failing_since,
            disabled_at=endpoint.disabled_at,
        )


class NewWebhookOut(WebhookOut):
    secret: str = Field(description="Signs every delivery (`Horizon-Signature`). Shown once: it cannot be read again")


class WebhookSecretOut(_Model):
    secret: str = Field(
        description=f"The new secret, shown once. The one it replaces signs too for {OVERLAP_HOURS} hours"
    )


class WebhookDeliveryOut(_Model):
    id: UUID
    webhook_id: UUID
    event_id: UUID = Field(description="The `id` in the body, the same in every attempt and for every webhook")
    event: EventType
    status: DeliveryStatus = Field(description="`failed`: no attempt is left, or the webhook was switched off")
    attempts: int = Field(description="Attempts made")
    next_attempt_at: datetime | None = Field(description="Null once it was delivered or failed")
    response_status: int | None = Field(description="The HTTP status of the last answer; null when none came")
    error_code: str | None = Field(
        description="Why the last attempt failed: `http_status`, `timeout`, `name_not_found`, `address_refused`, "
        "`tls_failed` or `connection_failed`; or why it ended without one: `expired`, `interrupted` or "
        "`webhook_disabled`"
    )
    created_at: datetime
    finished_at: datetime | None

    @classmethod
    def of(cls, delivery: Delivery) -> WebhookDeliveryOut:
        return cls(
            id=delivery.id,
            webhook_id=delivery.endpoint_id,
            event_id=delivery.event_id,
            event=delivery.type,
            status=delivery.status,
            attempts=delivery.attempts,
            next_attempt_at=delivery.next_attempt_at,
            response_status=delivery.response_status,
            error_code=delivery.error_code,
            created_at=delivery.created_at,
            finished_at=delivery.finished_at,
        )


@router.post(
    "/webhooks",
    status_code=201,
    response_model=NewWebhookOut,
    dependencies=[
        MANAGE,
        Depends(not_idempotent("the answer carries the secret, which is never stored readable; a retry makes another")),
    ],
)
@audited("webhook.created")
@raises(InvalidWebhookUrl, WebhookLimitReached)
async def create_webhook(body: WebhookIn, identity: Identity, actor: Caller, database: Database, box: Box) -> Response:
    """Send the tenant's events to an address of its own, signed with the secret in this answer, which is shown only
    here. A tenant has at most 10 webhooks."""
    made = await endpoints.create_endpoint(
        database, box, identity.tenant, url=body.url, events=body.events, actor=actor
    )
    out = NewWebhookOut(**WebhookOut.of(made.endpoint).model_dump(), secret=made.secret)
    return JSONResponse(out.model_dump(mode="json"), status_code=201, headers=NO_STORE)


@router.get("/webhooks", dependencies=[MANAGE])
@raises()
async def list_webhooks(
    identity: Identity, database: Database, page: Annotated[PageParams, Depends(page_params)]
) -> CursorPage[WebhookOut]:
    """The tenant's webhooks, the newest first, without their secrets."""
    found, cursor = await endpoints.list_endpoints(database, identity.tenant, page)
    return CursorPage[WebhookOut](items=[WebhookOut.of(one) for one in found], next_cursor=cursor)


@router.get("/webhooks/{webhook_id}", dependencies=[MANAGE])
@raises(WebhookNotFound)
async def read_webhook(webhook_id: UUID, identity: Identity, database: Database) -> WebhookOut:
    return WebhookOut.of(await endpoints.get_endpoint(database, identity.tenant, webhook_id))


@router.delete("/webhooks/{webhook_id}", status_code=204, response_class=Response, dependencies=[MANAGE])
@audited("webhook.deleted")
@raises(WebhookNotFound)
async def delete_webhook(webhook_id: UUID, identity: Identity, actor: Caller, database: Database) -> None:
    """Delete the webhook and its deliveries. An attempt already on its way still arrives."""
    await endpoints.delete_endpoint(database, identity.tenant, webhook_id, actor=actor)


@router.post(
    "/webhooks/{webhook_id}:rotate-secret",
    response_model=WebhookSecretOut,
    dependencies=[
        MANAGE,
        Depends(not_idempotent("the answer carries the secret, which is never stored readable; a retry makes another")),
    ],
)
@audited("webhook.secret_rotated")
@raises(WebhookNotFound)
async def rotate_webhook_secret(
    webhook_id: UUID, identity: Identity, actor: Caller, database: Database, box: Box
) -> Response:
    """Replace the secret. For 24 hours each delivery has a signature of the new one and one of the secret it replaces;
    rotating again before that ends the older one at once."""
    secret = await endpoints.rotate_secret(database, box, identity.tenant, webhook_id, actor=actor)
    return JSONResponse(WebhookSecretOut(secret=secret).model_dump(mode="json"), headers=NO_STORE)


@router.post(
    "/webhooks/{webhook_id}:enable",
    dependencies=[MANAGE, Depends(not_idempotent("a webhook that is on stays as it is"))],
)
@audited("webhook.enabled")
@raises(WebhookNotFound)
async def enable_webhook(webhook_id: UUID, identity: Identity, actor: Caller, database: Database) -> WebhookOut:
    """Switch on again a webhook that was switched off because it kept failing. It gets the events from now on."""
    return WebhookOut.of(await endpoints.enable_endpoint(database, identity.tenant, webhook_id, actor=actor))


@router.get("/webhook-deliveries", dependencies=[MANAGE])
@raises()
async def list_webhook_deliveries(
    identity: Identity,
    database: Database,
    page: Annotated[PageParams, Depends(page_params)],
    webhook_id: Annotated[UUID | None, Query(description="Only the deliveries of this webhook")] = None,
) -> CursorPage[WebhookDeliveryOut]:
    """The log of the last 90 days, the newest first: how often each event was sent, and how the last attempt ended."""
    found, cursor = await endpoints.list_deliveries(database, identity.tenant, page, endpoint_id=webhook_id)
    return CursorPage[WebhookDeliveryOut](items=[WebhookDeliveryOut.of(one) for one in found], next_cursor=cursor)
