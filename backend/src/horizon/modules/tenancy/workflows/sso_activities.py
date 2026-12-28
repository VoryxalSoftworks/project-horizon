"""The activities of a tenant's sign-in, on the identity worker's `horizon-identity` queue (issue #37)."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from temporalio import activity
from temporalio.exceptions import ApplicationError

from horizon.core.auditing import audited, not_audited
from horizon.core.tenancy import TenantContext, current_tenant
from horizon.core.workflows.conventions import TenantScoped
from horizon.modules.audit.api import Actor
from horizon.modules.tenancy.application.organizations import IdentityProviderRefused
from horizon.modules.tenancy.application.sso_changes import SsoWorker
from horizon.modules.tenancy.domain.errors import TenantNotFound
from horizon.modules.tenancy.workflows.sso_change import APPLY, FAIL


def _tenant() -> TenantContext:
    context = current_tenant()  # bound by the worker's interceptor from the verified grant
    if context is None:
        raise ApplicationError("no tenant context: activities run behind TenantGrantInterceptor", non_retryable=True)
    return context


class SsoActivities:
    def __init__(self, worker: SsoWorker) -> None:
        self._worker = worker

    @activity.defn(name=APPLY)
    @audited("sso.domain_verified", "sso.domain_removed", "sso.connection_changed")
    async def apply(self, _arg: TenantScoped) -> None:
        info = activity.info()
        try:
            await self._worker.apply(
                _tenant(), actor=Actor.system(info.workflow_id or "unknown"), again=info.attempt > 1
            )
        except TenantNotFound as error:
            raise ApplicationError(str(error), type=error.code, non_retryable=True) from None
        except IdentityProviderRefused as error:  # the members client, its secret or its roles: a person must look
            raise ApplicationError(str(error), type="identity_provider_refused", non_retryable=True) from None

    @activity.defn(name=FAIL)
    @not_audited("says that a change was not made; the request for it is audited")
    async def fail(self, _arg: TenantScoped) -> None:
        await self._worker.give_up(_tenant())


def sso_activities(worker: SsoWorker) -> Sequence[Callable[..., Any]]:
    activities = SsoActivities(worker)
    return [activities.apply, activities.fail]
