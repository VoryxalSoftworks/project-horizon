"""The activities of the notifications worker. They take the tenant from the verified grant, never from the input."""

from __future__ import annotations

from uuid import UUID

from temporalio import activity
from temporalio.exceptions import ApplicationError

from horizon.core.auditing import not_audited
from horizon.core.tenancy import TenantContext, current_tenant
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.notifications.application import delivery
from horizon.modules.notifications.workflows.mail import DUE, PURGE, SEND, MailInput, SendInput


def _tenant() -> TenantContext:
    context = current_tenant()  # bound by the worker's interceptor from the verified grant
    if context is None:
        raise ApplicationError("no tenant context: activities run behind TenantGrantInterceptor", non_retryable=True)
    return context


class MailActivities:
    def __init__(self, unit_of_work: UnitOfWork, mailer: delivery.Mailer, web_url: str) -> None:
        self._unit_of_work, self._mailer, self._web_url = unit_of_work, mailer, web_url

    @activity.defn(name=DUE)
    @not_audited("reads which mail is due")
    async def due(self, arg: MailInput) -> list[str]:
        return [str(notice_id) for notice_id in await delivery.due_mail(self._unit_of_work, _tenant())]

    @activity.defn(name=SEND)
    @not_audited("sends a notification its user asked for; the delivery keeps every attempt")
    async def send(self, arg: SendInput) -> str:
        outcome = await delivery.send_mail(
            self._unit_of_work, _tenant(), UUID(arg.notice_id), mailer=self._mailer, web_url=self._web_url
        )
        return outcome.value

    @activity.defn(name=PURGE)
    @not_audited("removes notifications after their retention")
    async def purge(self, arg: MailInput) -> int:
        return await delivery.purge_old(self._unit_of_work, _tenant(), beat=activity.heartbeat)
