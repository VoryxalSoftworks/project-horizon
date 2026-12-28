"""Sending the mail of a notice. Each attempt is counted before the mail goes, so a process that dies while it sends
leaves the delivery due again later, never lost and never tried without end. That mail may go twice, since SMTP cannot
say whether a mail whose answer was lost was taken: both have the same `Message-ID`."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import timedelta
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from opentelemetry import metrics

from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.identity import api as identity
from horizon.modules.notifications.domain.notices import MAX_AGE, MAX_ATTEMPTS, RETENTION, DeliveryStatus, wait_after
from horizon.modules.notifications.domain.templates import TEMPLATES, MailLanguage, mail_language, shown
from horizon.modules.notifications.infrastructure import tables
from horizon.modules.notifications.infrastructure.mailer import Mail, MailError, MailRefused, MailServerDown
from horizon.modules.tenancy import api as tenancy

logger = logging.getLogger("horizon.notifications")

BATCH = 50  # deliveries read at a time
PURGE_BATCH = 1_000
MAX_PURGE_STATEMENTS = 50


class Mailer(Protocol):
    def send(self, mail: Mail) -> None:
        """Hand the mail to the server, or raise a `MailError`. Blocks."""


class Outcome(StrEnum):
    """How an attempt ended."""

    SENT = "sent"
    SKIPPED = "skipped"
    FAILED = "failed"  # no more attempts
    DEFERRED = "deferred"  # another attempt follows
    SERVER_DOWN = "server_down"  # so does one here, and no other mail can go now
    NOT_DUE = "not_due"


async def due_mail(unit_of_work: UnitOfWork, context: TenantContext) -> list[UUID]:
    """The notices whose mail is due, at most `BATCH`."""
    async with unit_of_work.transaction(context) as connection:
        return await tables.due_deliveries(connection, BATCH)


async def send_mail(
    unit_of_work: UnitOfWork, context: TenantContext, notice_id: UUID, *, mailer: Mailer, web_url: str
) -> Outcome:
    """One attempt at the notice's mail, if it is due. The address is read now and kept nowhere."""
    async with unit_of_work.transaction(context) as connection:
        delivery = await tables.lock_due(connection, notice_id)
        if delivery is None:
            return Outcome.NOT_DUE
        if delivery.attempts >= MAX_ATTEMPTS:  # the last attempt never said how it went
            await tables.finish(connection, notice_id, DeliveryStatus.FAILED, "interrupted")
            return _log(notice_id, delivery.attempts, Outcome.FAILED, "interrupted")
        if delivery.age > MAX_AGE:
            await tables.finish(connection, notice_id, DeliveryStatus.FAILED, "expired")
            return _log(notice_id, delivery.attempts, Outcome.FAILED, "expired")
        contact = await tenancy.mail_contact(connection, delivery.user_id)
        if contact is None:
            await tables.finish(connection, notice_id, DeliveryStatus.SKIPPED, "no_address")
            return _log(notice_id, delivery.attempts, Outcome.SKIPPED, "no_address")
        language = mail_language(await identity.chosen_locale(connection, delivery.user_id), contact.locale)
        attempt = delivery.attempts + 1
        await tables.count_attempt(connection, notice_id, attempt, wait_after(attempt))

    try:
        await asyncio.to_thread(mailer.send, _mail(delivery, contact.email, language, web_url))
    except MailError as error:
        ends = isinstance(error, MailRefused) or attempt == MAX_ATTEMPTS
        async with unit_of_work.transaction(context) as connection:
            if ends:
                await tables.finish(connection, notice_id, DeliveryStatus.FAILED, error.code)
            else:
                await tables.record_error(connection, notice_id, error.code)
        if isinstance(error, MailServerDown):
            _log(notice_id, attempt, Outcome.FAILED if ends else Outcome.SERVER_DOWN, error.code)
            return Outcome.SERVER_DOWN  # also after the last attempt: the caller must not go on to the next mail
        return _log(notice_id, attempt, Outcome.FAILED if ends else Outcome.DEFERRED, error.code)
    async with unit_of_work.transaction(context) as connection:
        await tables.finish(connection, notice_id, DeliveryStatus.SENT)
    return _log(notice_id, attempt, Outcome.SENT, None)


def _mail(delivery: tables.Delivery, email: str, language: MailLanguage, web_url: str) -> Mail:
    template = TEMPLATES[delivery.kind][language]
    link = f"{web_url}{delivery.about.path}"
    body = template.body.format(scope=shown(delivery.kind, delivery.scope, language), link=link)
    return Mail(str(delivery.notice_id), email, language, template.subject, body)


async def purge_old(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    *,
    keep: timedelta = RETENTION,
    beat: Callable[[], None] = lambda: None,
) -> int:
    """Delete the notices older than `keep` and the log of their deliveries. Returns how many."""
    purged = 0
    for _ in range(MAX_PURGE_STATEMENTS):
        async with unit_of_work.transaction(context) as connection:
            deleted = await tables.delete_older(connection, keep, PURGE_BATCH)
        purged += deleted
        beat()
        if deleted < PURGE_BATCH:
            break
    return purged


def _log(notice_id: UUID, attempt: int, outcome: Outcome, error_code: str | None) -> Outcome:
    metrics.get_meter("horizon.notifications").create_counter(
        "horizon.notifications.mail", description="Attempts at a notification's mail, by how they ended"
    ).add(1, {"outcome": outcome.value})
    logger.log(
        logging.WARNING if outcome is Outcome.FAILED else logging.INFO,
        "notification mail",
        extra={
            "notification_id": str(notice_id),
            "attempt": attempt,
            "outcome": outcome.value,
            "error_code": error_code,
        },
    )
    return outcome
