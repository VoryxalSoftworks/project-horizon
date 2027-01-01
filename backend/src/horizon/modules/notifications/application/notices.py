"""A user's notices: made from the outbox's events, read and marked by the user, kept where they want them."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.deadlines import Phase
from horizon.core.http.pagination import PageParams
from horizon.core.ids import uuid7
from horizon.core.outbox import Consumer, Event, first_delivery
from horizon.core.permissions import Permission
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.identity import api as identity
from horizon.modules.notifications.domain.errors import NotificationNotFound
from horizon.modules.notifications.domain.notices import (
    ALWAYS_TOLD,
    MISSED_TOPIC,
    MOST_TOLD,
    PURCHASES_SCOPE,
    SUPPORT_SCOPE,
    TOPICS,
    URGENT_TOPIC,
    About,
    Channels,
    Notice,
    NoticeKind,
)
from horizon.modules.notifications.infrastructure import tables
from horizon.modules.planning import api as planning
from horizon.modules.sop import api as sop
from horizon.modules.tenancy import api as tenancy

logger = logging.getLogger("horizon.notifications")

_DEADLINES = {Phase.SOON: NoticeKind.DEADLINE_SOON, Phase.PASSED: NoticeKind.DEADLINE_PASSED}


def consumers(unit_of_work: UnitOfWork) -> Sequence[Consumer]:
    """The outbox consumers, one per topic: each writes the notice of its event, once. They send no mail: the
    dispatcher delivers a tenant's events in order, and a slow mail server would hold them all."""
    runs = [_consumer(unit_of_work, topic, kind) for topic, kind in TOPICS.items()]
    support = (
        (tenancy.REQUESTED_TOPIC, NoticeKind.SUPPORT_REQUESTED),
        (tenancy.OPENED_TOPIC, NoticeKind.SUPPORT_OPENED),
    )
    return [
        *runs,
        _consumer(unit_of_work, MISSED_TOPIC, NoticeKind.SCHEDULE_MISSED),
        _comment_consumer(unit_of_work),
        _ending_consumer(unit_of_work, tenancy.SSO_ENDING_TOPIC, NoticeKind.SSO_ENDING),
        _ending_consumer(unit_of_work, identity.SCIM_KEY_ENDING_TOPIC, NoticeKind.SCIM_KEY_ENDING),
        _sop_deadline_consumer(unit_of_work),
        _review_deadline_consumer(unit_of_work),
        _purchases_consumer(unit_of_work),
        *(_support_consumer(unit_of_work, topic, kind) for topic, kind in support),
    ]


def _consumer(unit_of_work: UnitOfWork, topic: str, kind: NoticeKind) -> Consumer:
    """Tells the one user that the event names: of their run, or of their schedule's start that made none."""

    async def handle(context: TenantContext, event: Event) -> None:
        user_id = event.payload.get("requested_by")
        if not user_id:  # an API key's run or schedule, or an event from before users were kept
            return
        async with unit_of_work.transaction(context) as connection:
            if not await first_delivery(connection, context, consumer, event):
                return
            missed = kind is NoticeKind.SCHEDULE_MISSED
            about = About(schedule=True) if missed else About(run_id=UUID(str(event.payload["run_id"])))
            made = await _tell(connection, context, [str(user_id)], kind, about, str(event.payload["scope"]))
        _log(kind, made)

    consumer = Consumer(f"notifications.on_{kind.value}", topic, handle)
    return consumer


def _comment_consumer(unit_of_work: UnitOfWork) -> Consumer:
    """The event has the comment's id only: whom it tells is read now, and nobody is told of one that was deleted."""

    async def handle(context: TenantContext, event: Event) -> None:
        comment_id = UUID(str(event.payload["comment_id"]))
        async with unit_of_work.transaction(context) as connection:
            if not await first_delivery(connection, context, consumer, event):
                return
            told = await planning.told_of(connection, comment_id)
            if told is None:
                return
            about = About(plan_version_id=told.plan_version_id, comment_id=comment_id)
            made = {
                kind: await _tell(connection, context, user_ids, kind, about, told.scope)
                for kind, user_ids in (
                    (NoticeKind.COMMENT_MENTION, told.mentioned),
                    (NoticeKind.COMMENT_REPLY, told.others),
                )
            }
        for kind, notice_ids in made.items():
            _log(kind, notice_ids)

    consumer = Consumer("notifications.on_comment_added", planning.ADDED_TOPIC, handle)
    return consumer


def _ending_consumer(unit_of_work: UnitOfWork, topic: str, kind: NoticeKind) -> Consumer:
    """The event says how many days were left on its own day. The tenant admins are read now."""

    async def handle(context: TenantContext, event: Event) -> None:
        last_day = event.created_at.astimezone(UTC).date() + timedelta(days=int(event.payload["days_left"] or 0))
        async with unit_of_work.transaction(context) as connection:
            if not await first_delivery(connection, context, consumer, event):
                return
            admins = await tenancy.active_tenant_admins(connection)
            made = await _tell(connection, context, admins, kind, About(), last_day.isoformat())
        _log(kind, made)

    consumer = Consumer(f"notifications.on_{kind.value}", topic, handle)
    return consumer


def _sop_deadline_consumer(unit_of_work: UnitOfWork) -> Consumer:
    """Whom a deadline of an S&OP cycle tells is read now: nobody, when its stage was passed or its task ended."""

    async def handle(context: TenantContext, event: Event) -> None:
        kind = _DEADLINES[Phase(str(event.payload["phase"]))]
        async with unit_of_work.transaction(context) as connection:
            if not await first_delivery(connection, context, consumer, event):
                return
            told = await sop.told_of(connection, event.payload)
            if told is None:
                return
            about = About(
                plan_version_id=told.plan_version_id,
                sop_cycle_id=told.cycle_id,
                sop_stage=told.stage,
                sop_task_id=told.task_id,
            )
            made = await _tell(connection, context, told.user_ids, kind, about, told.scope)
        _log(kind, made)

    consumer = Consumer("notifications.on_sop_deadline", sop.SOP_DEADLINE_TOPIC, handle)
    return consumer


def _review_deadline_consumer(unit_of_work: UnitOfWork) -> Consumer:
    """The owners of a plan's demand review who have yet to sign, read now."""

    async def handle(context: TenantContext, event: Event) -> None:
        kind = _DEADLINES[Phase(str(event.payload["phase"]))]
        version_id, due_at = UUID(str(event.payload["plan_version_id"])), str(event.payload["due_at"])
        async with unit_of_work.transaction(context) as connection:
            if not await first_delivery(connection, context, consumer, event):
                return
            told = await planning.review_told(
                connection, version_id, int(event.payload["round"] or 0), datetime.fromisoformat(due_at)
            )
            if told is None:
                return
            made = await _tell(connection, context, told.user_ids, kind, About(plan_version_id=version_id), told.scope)
        _log(kind, made)

    consumer = Consumer("notifications.on_review_deadline", planning.REVIEW_DEADLINE_TOPIC, handle)
    return consumer


def _purchases_consumer(unit_of_work: UnitOfWork) -> Consumer:
    """Who can decide on suggestions, read now, but not whoever asked for the calculation: they are looking at it."""

    async def handle(context: TenantContext, event: Event) -> None:
        kind, about = NoticeKind.URGENT_PURCHASES, About(calculation_id=UUID(str(event.payload["calculation_id"])))
        async with unit_of_work.transaction(context) as connection:
            if not await first_delivery(connection, context, consumer, event):
                return
            planners = await tenancy.members_who_can(connection, Permission.RECOMMENDATIONS_MANAGE, limit=MOST_TOLD)
            told = [one for one in planners if one != event.payload.get("requested_by")]
            made = await _tell(connection, context, told, kind, about, PURCHASES_SCOPE)
        _log(kind, made)

    consumer = Consumer("notifications.on_urgent_purchases", URGENT_TOPIC, handle)
    return consumer


def _support_consumer(unit_of_work: UnitOfWork, topic: str, kind: NoticeKind) -> Consumer:
    """Every active tenant admin, read now. The notice names no reason and no access: the screen lists them."""

    async def handle(context: TenantContext, event: Event) -> None:
        async with unit_of_work.transaction(context) as connection:
            if not await first_delivery(connection, context, consumer, event):
                return
            admins = await tenancy.active_tenant_admins(connection)
            made = await _tell(connection, context, admins, kind, About(support=True), SUPPORT_SCOPE)
        _log(kind, made)

    consumer = Consumer(f"notifications.on_{kind.value}", topic, handle)
    return consumer


async def _tell(
    connection: AsyncConnection,
    context: TenantContext,
    user_ids: Sequence[str],
    kind: NoticeKind,
    about: About,
    scope: str,
) -> list[UUID]:
    """Write a notice for each user, where they want this kind; none for one who wants it nowhere. Everywhere for a kind
    that nobody can switch off."""
    ask = bool(user_ids) and kind not in ALWAYS_TOLD
    chosen = await tables.read_channels_of(connection, user_ids, kind) if ask else {}
    made = []
    for user_id in user_ids:
        channels = chosen.get(user_id, Channels())
        if channels.in_app or channels.mail:
            made.append(uuid7())
            await tables.add_notice(connection, context.tenant_id, made[-1], user_id, kind, about, scope, channels)
    return made


def _log(kind: NoticeKind, notice_ids: Sequence[UUID]) -> None:
    for notice_id in notice_ids:
        logger.info("notification made", extra={"notification_id": str(notice_id), "kind": kind.value})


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
    """Where the user wants each kind of notice, every kind that they can choose included."""
    async with unit_of_work.transaction(context) as connection:
        chosen = await tables.read_channels(connection, user_id)
    return {kind: chosen.get(kind, Channels()) for kind in NoticeKind if kind not in ALWAYS_TOLD}


async def set_channels(
    unit_of_work: UnitOfWork, context: TenantContext, user_id: str, chosen: Mapping[NoticeKind, Channels]
) -> dict[NoticeKind, Channels]:
    """Save where the user wants the kinds in `chosen`; the others stay as they are. Returns every kind."""
    async with unit_of_work.transaction(context) as connection:
        await tables.save_channels(connection, context.tenant_id, user_id, chosen)
    return await get_channels(unit_of_work, context, user_id)
