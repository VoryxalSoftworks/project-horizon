"""The activities of the webhooks worker. They take the tenant from the verified grant, never from the input."""

from __future__ import annotations

from uuid import UUID

from cryptography.exceptions import InvalidTag
from temporalio import activity
from temporalio.exceptions import ApplicationError

from horizon.core.auditing import audited, not_audited
from horizon.core.tenancy import TenantContext, current_tenant
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor
from horizon.modules.webhooks.application import delivery
from horizon.modules.webhooks.infrastructure.secret_box import SecretBox
from horizon.modules.webhooks.workflows.deliver import DUE, PURGE, SEND, DeliverInput, DueInput, DueItem, SendInput


def _tenant() -> TenantContext:
    context = current_tenant()  # bound by the worker's interceptor from the verified grant
    if context is None:
        raise ApplicationError("no tenant context: activities run behind TenantGrantInterceptor", non_retryable=True)
    return context


class WebhookActivities:
    def __init__(self, unit_of_work: UnitOfWork, box: SecretBox, sender: delivery.Sender) -> None:
        self._unit_of_work, self._box, self._sender = unit_of_work, box, sender

    @activity.defn(name=DUE)
    @not_audited("reads which deliveries are due")
    async def due(self, arg: DueInput) -> list[DueItem]:
        found = await delivery.due(self._unit_of_work, _tenant(), without=[UUID(one) for one in arg.without])
        return [DueItem(str(delivery_id), str(endpoint_id)) for delivery_id, endpoint_id in found]

    @activity.defn(name=SEND)
    @audited("webhook.disabled")
    async def send(self, arg: SendInput) -> str:
        actor = Actor.system(activity.info().workflow_id or "unknown")
        try:
            outcome = await delivery.attempt(
                self._unit_of_work, self._box, self._sender, _tenant(), UUID(arg.delivery_id), actor=actor
            )
        except InvalidTag:
            raise ApplicationError("the endpoint's secret does not open", non_retryable=True) from None
        return outcome.value

    @activity.defn(name=PURGE)
    @not_audited("removes the log of deliveries after its retention")
    async def purge(self, arg: DeliverInput) -> int:
        return await delivery.purge_old(self._unit_of_work, _tenant(), beat=activity.heartbeat)
