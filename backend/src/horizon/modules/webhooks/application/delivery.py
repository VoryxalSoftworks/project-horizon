"""From an event to its deliveries, and one attempt at one. Each attempt is counted before the request goes, so a
process that dies while it sends leaves the delivery due again later, never lost and never tried without end. The
receiver may then get the event twice, with the same id."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import timedelta
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from opentelemetry import metrics
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.ids import uuid7
from horizon.core.outbox import Consumer, Event, first_delivery
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.webhooks.application.endpoints import TARGET
from horizon.modules.webhooks.domain.signature import HEADER, signature
from horizon.modules.webhooks.domain.webhooks import (
    MAX_AGE,
    MAX_ATTEMPTS,
    RETENTION,
    SOURCES,
    DeliveryStatus,
    Source,
    body_of,
    wait_after,
)
from horizon.modules.webhooks.infrastructure import tables
from horizon.modules.webhooks.infrastructure.secret_box import SecretBox
from horizon.modules.webhooks.infrastructure.sender import Refused, SendError, Unanswered

logger = logging.getLogger("horizon.webhooks")

BATCH = 50  # deliveries read at a time
PURGE_BATCH = 1_000
MAX_PURGE_STATEMENTS = 50
USER_AGENT = "Horizon-Webhooks/1"


class Sender(Protocol):
    async def send(self, url: str, headers: Mapping[str, str], body: bytes) -> int:
        """POST the body and return the 2xx status, or raise a `SendError`."""
        ...


class Outcome(StrEnum):
    """How an attempt ended."""

    DELIVERED = "delivered"
    DEFERRED = "deferred"  # another attempt follows
    FAILED = "failed"  # no more attempts
    NO_ANSWER = "no_answer"  # deferred or failed, and the endpoint's others would wait in vain too
    NOT_DUE = "not_due"


def consumers(unit_of_work: UnitOfWork) -> Sequence[Consumer]:
    """The outbox consumers, one per topic: each writes a delivery for every endpoint that wants its event, once. They
    send nothing: the dispatcher delivers a tenant's events in order, and a slow endpoint would hold them all."""
    return [_consumer(unit_of_work, topic, source) for topic, source in SOURCES.items()]


def _consumer(unit_of_work: UnitOfWork, topic: str, source: Source) -> Consumer:
    async def handle(context: TenantContext, event: Event) -> None:
        async with unit_of_work.transaction(context) as connection:
            if not await first_delivery(connection, context, consumer, event):
                return
            endpoint_ids = await tables.subscribed(connection, source.type, event.created_at)
            if not endpoint_ids:
                return
            data = {name: event.payload[name] for name in source.fields}
            rows = [
                {
                    "tenant_id": context.tenant_id,
                    "id": uuid7(),
                    "endpoint_id": endpoint_id,
                    "event_id": event.event_id,
                    "event_type": source.type.value,
                    "event_at": event.created_at,
                    "data": data,
                }
                for endpoint_id in endpoint_ids
            ]
            await tables.add_deliveries(connection, rows)
        logger.info("webhook deliveries made", extra={"event_type": source.type.value, "deliveries": len(rows)})

    consumer = Consumer(f"webhooks.on_{topic.replace('.', '_')}", topic, handle)
    return consumer


async def due(
    unit_of_work: UnitOfWork, context: TenantContext, *, without: Sequence[UUID] = ()
) -> list[tuple[UUID, UUID]]:
    """The deliveries that are due and their endpoints, at most `BATCH`, except those of the endpoints `without`."""
    async with unit_of_work.transaction(context) as connection:
        return await tables.due_deliveries(connection, BATCH, without=without)


async def attempt(
    unit_of_work: UnitOfWork,
    box: SecretBox,
    sender: Sender,
    context: TenantContext,
    delivery_id: UUID,
    *,
    actor: Actor,
    clock: Callable[[], float] = time.time,
) -> Outcome:
    """One attempt at the delivery, if it is due. `actor` is who switches the endpoint off, if this does."""
    async with unit_of_work.transaction(context) as connection:
        delivery = await tables.read_due(connection, delivery_id)
        if delivery is None:
            return Outcome.NOT_DUE
        over = _why_over(delivery)
        if over is not None:
            if not await tables.finish(connection, delivery_id, DeliveryStatus.FAILED, error_code=over):
                return Outcome.NOT_DUE
            if delivery.attempts:
                await _switch_off(connection, context, delivery.endpoint_id, actor)
            return _log(delivery, delivery.attempts, Outcome.FAILED, over)

    # Before the attempt is counted, and outside a transaction: the key service may be slow or down.
    secrets = [await box.open(context, delivery.endpoint_id, delivery.secret)]
    if delivery.previous is not None:
        secrets.append(await box.open(context, delivery.endpoint_id, delivery.previous))
    number = delivery.attempts + 1
    async with unit_of_work.transaction(context) as connection:
        if not await tables.count_attempt(connection, delivery, wait_after(number)):
            return Outcome.NOT_DUE

    body = body_of(delivery.event_id, delivery.type, delivery.event_at, delivery.data)
    headers = {
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
        HEADER: signature(secrets, int(clock()), body),
    }
    try:
        status = await sender.send(delivery.url, headers, body)
    except SendError as error:
        return await _failed(unit_of_work, context, delivery, number, error, actor)
    async with unit_of_work.transaction(context) as connection:
        await tables.finish(connection, delivery_id, DeliveryStatus.DELIVERED, response_status=status)
        await tables.mark_healthy(connection, delivery.endpoint_id)
    return _log(delivery, number, Outcome.DELIVERED, None)


def _why_over(delivery: tables.DueDelivery) -> str | None:
    if delivery.disabled:
        return "webhook_disabled"
    if delivery.attempts >= MAX_ATTEMPTS:  # the last attempt never said how it went
        return "interrupted"
    return "expired" if delivery.age > MAX_AGE else None


async def _failed(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    delivery: tables.DueDelivery,
    number: int,
    error: SendError,
    actor: Actor,
) -> Outcome:
    ends = number == MAX_ATTEMPTS
    status = error.status if isinstance(error, Refused) else None
    async with unit_of_work.transaction(context) as connection:
        await tables.mark_failing(connection, delivery.endpoint_id)
        await tables.record_failure(connection, delivery.id, error.code, status)
        if ends:
            await tables.finish(connection, delivery.id, DeliveryStatus.FAILED, error_code=error.code)
            await _switch_off(connection, context, delivery.endpoint_id, actor)
    outcome = _log(delivery, number, Outcome.FAILED if ends else Outcome.DEFERRED, error.code)
    return Outcome.NO_ANSWER if isinstance(error, Unanswered) else outcome


async def _switch_off(connection: AsyncConnection, context: TenantContext, endpoint_id: UUID, actor: Actor) -> None:
    """Switch off an endpoint that nothing has reached for days, once a delivery ended without success."""
    if await tables.disable_if_failing(connection, endpoint_id):
        await record(connection, context.tenant_id, actor, "webhook.disabled", target=(TARGET, endpoint_id))
        logger.warning("webhook switched off", extra={"webhook_id": str(endpoint_id)})


async def purge_old(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    *,
    keep: timedelta = RETENTION,
    beat: Callable[[], None] = lambda: None,
) -> int:
    """Delete the deliveries older than `keep`. Returns how many."""
    purged = 0
    for _ in range(MAX_PURGE_STATEMENTS):
        async with unit_of_work.transaction(context) as connection:
            deleted = await tables.delete_older(connection, keep, PURGE_BATCH)
        purged += deleted
        beat()
        if deleted < PURGE_BATCH:
            break
    return purged


def _log(delivery: tables.DueDelivery, attempts: int, outcome: Outcome, error_code: str | None) -> Outcome:
    metrics.get_meter("horizon.webhooks").create_counter(
        "horizon.webhooks.deliveries", description="Attempts at a webhook delivery, by how they ended"
    ).add(1, {"outcome": outcome.value})
    logger.info(
        "webhook delivery",
        extra={
            "delivery_id": str(delivery.id),
            "webhook_id": str(delivery.endpoint_id),
            "attempt": attempts,
            "outcome": outcome.value,
            "error_code": error_code,
        },
    )
    return outcome
