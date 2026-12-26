"""A user's notices: made from the outbox's events, read and marked by the user, kept where they want them."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from uuid import UUID

from horizon.core.http.pagination import PageParams
from horizon.core.ids import uuid7
from horizon.core.outbox import Consumer, Event, first_delivery
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.notifications.domain.errors import NotificationNotFound
from horizon.modules.notifications.domain.notices import TOPICS, Channels, Notice, NoticeKind
from horizon.modules.notifications.infrastructure import tables

logger = logging.getLogger("horizon.notifications")


def consumers(unit_of_work: UnitOfWork) -> Sequence[Consumer]:
    """The outbox consumers, one per topic: each writes the notice of its event, once. They send no mail: the
    dispatcher delivers a tenant's events in order, and a slow mail server would hold them all."""
    return [_consumer(unit_of_work, topic, kind) for topic, kind in TOPICS.items()]


def _consumer(unit_of_work: UnitOfWork, topic: str, kind: NoticeKind) -> Consumer:
    async def handle(context: TenantContext, event: Event) -> None:
        user_id = event.payload.get("requested_by")
        if not user_id:  # an API key's run, or an event from before users were kept
            return
        async with unit_of_work.transaction(context) as connection:
            if not await first_delivery(connection, context, consumer, event):
                return
            channels = (await tables.read_channels(connection, str(user_id))).get(kind, Channels())
            if not (channels.in_app or channels.mail):
                return
            notice_id = uuid7()
            await tables.add_notice(
                connection,
                context.tenant_id,
                notice_id,
                str(user_id),
                kind,
                UUID(str(event.payload["run_id"])),
                str(event.payload["scope"]),
                channels,
            )
        logger.info("notification made", extra={"notification_id": str(notice_id), "kind": kind.value})

    consumer = Consumer(f"notifications.on_{kind.value}", topic, handle)
    return consumer


async def list_notices(
    unit_of_work: UnitOfWork, context: TenantContext, user_id: str, page: PageParams, *, unread: bool
) -> tuple[list[Notice], str | None]:
    async with unit_of_work.transaction(context) as connection:
        return await tables.list_notices(connection, user_id, page, unread=unread)


async def count_unread(unit_of_work: UnitOfWork, context: TenantContext, user_id: str) -> int:
    async with unit_of_work.transaction(context) as connection:
        return await tables.count_unread(connection, user_id)


async def mark_read(unit_of_work: UnitOfWork, context: TenantContext, user_id: str, notice_id: UUID) -> None:
    async with unit_of_work.transaction(context) as connection:
        if not await tables.mark_read(connection, user_id, notice_id):
            raise NotificationNotFound("no such notification")


async def mark_all_read(unit_of_work: UnitOfWork, context: TenantContext, user_id: str) -> None:
    async with unit_of_work.transaction(context) as connection:
        await tables.mark_all_read(connection, user_id)


async def get_channels(unit_of_work: UnitOfWork, context: TenantContext, user_id: str) -> dict[NoticeKind, Channels]:
    """Where the user wants each kind of notice, every kind included."""
    async with unit_of_work.transaction(context) as connection:
        chosen = await tables.read_channels(connection, user_id)
    return {kind: chosen.get(kind, Channels()) for kind in NoticeKind}


async def set_channels(
    unit_of_work: UnitOfWork, context: TenantContext, user_id: str, chosen: Mapping[NoticeKind, Channels]
) -> dict[NoticeKind, Channels]:
    """Save where the user wants the kinds in `chosen`; the others stay as they are. Returns every kind."""
    async with unit_of_work.transaction(context) as connection:
        await tables.save_channels(connection, context.tenant_id, user_id, chosen)
    return await get_channels(unit_of_work, context, user_id)
