"""The worker interceptor that checks every activity's tenant grant before the activity runs (ADR-0016).

An activity runs only with a `TenantScoped` first argument whose grant verifies for the running workflow
(horizon.core.grants). Then the interceptor binds the `TenantContext` (`current_tenant()`) and the log field
for the activity's duration; the SDK copies both into the thread of a synchronous activity. Activity authors
cannot skip the check: it is the worker's, not theirs.

A rejected grant fails the activity without retries (`TenantGrantRejected`): retrying cannot fix it. A key
service outage is an ordinary, retried failure.
"""

from __future__ import annotations

import logging
from typing import Any

from temporalio import activity
from temporalio.exceptions import ApplicationError
from temporalio.worker import ActivityInboundInterceptor, ExecuteActivityInput, Interceptor

from horizon.core.grants import GrantRejected, TenantGrants
from horizon.core.logging import bind_tenant
from horizon.core.tenancy import use_tenant
from horizon.core.workflows.conventions import TenantScoped

REJECTED = "TenantGrantRejected"
logger = logging.getLogger("horizon.workflows.grants")


class TenantGrantInterceptor(Interceptor):
    def __init__(self, grants: TenantGrants) -> None:
        self._grants = grants

    def intercept_activity(self, next: ActivityInboundInterceptor) -> ActivityInboundInterceptor:
        return _VerifyGrant(next, self._grants)


class _VerifyGrant(ActivityInboundInterceptor):
    def __init__(self, next: ActivityInboundInterceptor, grants: TenantGrants) -> None:
        super().__init__(next)
        self._grants = grants

    async def execute_activity(self, input: ExecuteActivityInput) -> Any:  # noqa: ANN401 - the activity's result
        info = activity.info()
        arg = input.args[0] if input.args else None
        try:
            if not isinstance(arg, TenantScoped):
                raise GrantRejected("an activity takes a TenantScoped input")
            context = await self._grants.verify(
                arg.grant, workflow_id=info.workflow_id, workflow_type=info.workflow_type
            )
        except GrantRejected as exc:
            # The reason names the failed check; the grant's values (tenant, ids) stay out of logs and errors.
            logger.warning("tenant grant rejected", extra={"activity": info.activity_type, "reason": str(exc)})
            raise ApplicationError(str(exc), type=REJECTED, non_retryable=True) from None
        with use_tenant(context), bind_tenant(str(context.tenant_id)):
            return await self.next.execute_activity(input)
