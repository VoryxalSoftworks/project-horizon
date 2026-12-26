"""Public interface of the webhooks module: a tenant's own systems are told, by signed requests, how forecast runs ended
and which plans were published (issue #133, 09-api-design §5).

This is the only file other modules may import (repository-structure §2, enforced by import-linter).

- `consumers` are the outbox consumers that write the deliveries of an event, for the worker that dispatches the outbox.
- The scheduler starts the deliveries of a tenant with `start_due_webhooks` for each `WEBHOOK_KIND` row of
  `core.due_work`; the webhooks worker runs `WORKFLOWS` on `WEBHOOKS_TASK_QUEUE` with `delivery_activities`.
- `router` has the endpoints and the log.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.codec import TenantKeys
from horizon.modules.webhooks.application.delivery import Sender, consumers
from horizon.modules.webhooks.http.router import router
from horizon.modules.webhooks.infrastructure.secret_box import SecretBox
from horizon.modules.webhooks.infrastructure.sender import HttpsSender
from horizon.modules.webhooks.workflows.activities import WebhookActivities
from horizon.modules.webhooks.workflows.deliver import WEBHOOK_KIND, WEBHOOKS_TASK_QUEUE, WebhookDeliveryWorkflow
from horizon.modules.webhooks.workflows.starter import start_due_webhooks


def delivery_activities(unit_of_work: UnitOfWork, keys: TenantKeys, sender: Sender) -> Sequence[Callable[..., Any]]:
    """The activities of `WEBHOOKS_TASK_QUEUE`. `keys` open the signing secrets."""
    made = WebhookActivities(unit_of_work, SecretBox(keys), sender)
    return (made.due, made.send, made.purge)


WORKFLOWS: Sequence[type] = (WebhookDeliveryWorkflow,)

__all__ = [
    "WEBHOOKS_TASK_QUEUE",
    "WEBHOOK_KIND",
    "WORKFLOWS",
    "HttpsSender",
    "Sender",
    "consumers",
    "delivery_activities",
    "router",
    "start_due_webhooks",
]
