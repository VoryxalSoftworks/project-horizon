"""Public interface of the notifications module: users are told how their forecast runs ended (issue #115), of the
comments on plans that mention or answer them (issue #108) and, as tenant admins, of a certificate or client secret of
their company's sign-in that ends (issue #546), in the app and by mail.

This is the only file other modules may import (repository-structure §2, enforced by import-linter).

- `consumers` are the outbox consumers that write a notice for its user, for the worker that dispatches the outbox.
- The scheduler starts the mail of a tenant with `start_due_mail` for each `MAIL_KIND` row of `core.due_work`; the
  notifications worker runs `WORKFLOWS` on `NOTIFICATIONS_TASK_QUEUE` with `mail_activities`.
- `router` has the user's notices and preferences.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.notifications.application.delivery import Mailer
from horizon.modules.notifications.application.notices import consumers
from horizon.modules.notifications.http.router import router
from horizon.modules.notifications.infrastructure.mailer import SmtpMailer
from horizon.modules.notifications.workflows.activities import MailActivities
from horizon.modules.notifications.workflows.mail import (
    MAIL_KIND,
    NOTIFICATIONS_TASK_QUEUE,
    NotificationMailWorkflow,
)
from horizon.modules.notifications.workflows.starter import start_due_mail


def mail_activities(unit_of_work: UnitOfWork, mailer: Mailer, web_url: str) -> Sequence[Callable[..., Any]]:
    """The activities of `NOTIFICATIONS_TASK_QUEUE`. `web_url` starts the links in the mail."""
    made = MailActivities(unit_of_work, mailer, web_url)
    return (made.due, made.send, made.purge)


WORKFLOWS: Sequence[type] = (NotificationMailWorkflow,)

__all__ = [
    "MAIL_KIND",
    "NOTIFICATIONS_TASK_QUEUE",
    "WORKFLOWS",
    "Mailer",
    "SmtpMailer",
    "consumers",
    "mail_activities",
    "router",
    "start_due_mail",
]
