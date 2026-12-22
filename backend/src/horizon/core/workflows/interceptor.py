"""The worker interceptor that checks every activity's tenant grant before the activity runs (ADR-0016).

An activity runs only with a `TenantScoped` first argument whose grant verifies for the running workflow
(horizon.core.grants) and drives the workflow's run chain (horizon.core.workflows.runs). Then the interceptor
binds the `TenantContext` (`current_tenant()`) and the log field for the activity's duration; the SDK copies
both into the thread of a synchronous activity. Activity authors cannot skip the check: it is the worker's,
not theirs.

The run chain comes from the workflow side of the same interceptor: it stamps every activity it schedules with
`workflow.info().first_execution_run_id` in the `RUN_CHAIN` header. An activity without it is refused.

A rejected grant fails the activity without retries (`TenantGrantRejected`): retrying cannot fix it. A key
service or database outage is an ordinary, retried failure.
"""

from __future__ import annotations

import logging
from typing import Any

from temporalio import activity, workflow
from temporalio.api.common.v1 import Payload
from temporalio.exceptions import ApplicationError
from temporalio.worker import (
    ActivityInboundInterceptor,
    ExecuteActivityInput,
    Interceptor,
    StartActivityInput,
    StartLocalActivityInput,
    WorkflowInboundInterceptor,
    WorkflowInterceptorClassInput,
    WorkflowOutboundInterceptor,
)

from horizon.core.grants import GrantRejected, TenantGrants
from horizon.core.logging import bind_tenant
from horizon.core.tenancy import use_tenant
from horizon.core.workflows.conventions import TenantScoped
from horizon.core.workflows.runs import GrantRuns

REJECTED = "TenantGrantRejected"
RUN_CHAIN = "horizon-run-chain"
_ENCODING = {"encoding": b"binary/plain"}
logger = logging.getLogger("horizon.workflows.grants")


class TenantGrantInterceptor(Interceptor):
    def __init__(self, grants: TenantGrants, runs: GrantRuns) -> None:
        self._grants = grants
        self._runs = runs

    def intercept_activity(self, next: ActivityInboundInterceptor) -> ActivityInboundInterceptor:
        return _VerifyGrant(next, self._grants, self._runs)

    def workflow_interceptor_class(self, input: WorkflowInterceptorClassInput) -> type[WorkflowInboundInterceptor]:
        return _StampRunChain


class _StampRunChain(WorkflowInboundInterceptor):
    def init(self, outbound: WorkflowOutboundInterceptor) -> None:
        super().init(_StampActivities(outbound))


class _StampActivities(WorkflowOutboundInterceptor):
    def start_activity(self, input: StartActivityInput) -> workflow.ActivityHandle[Any]:
        input.headers = {**input.headers, RUN_CHAIN: _chain()}
        return super().start_activity(input)

    def start_local_activity(self, input: StartLocalActivityInput) -> workflow.ActivityHandle[Any]:
        input.headers = {**input.headers, RUN_CHAIN: _chain()}
        return super().start_local_activity(input)


def _chain() -> Payload:
    return Payload(metadata=_ENCODING, data=workflow.info().first_execution_run_id.encode())


def _read_chain(input: ExecuteActivityInput) -> str:
    payload = input.headers.get(RUN_CHAIN)
    if payload is None or not payload.data:
        raise GrantRejected("the activity names no run chain")
    try:
        return payload.data.decode()
    except UnicodeDecodeError:
        raise GrantRejected("the activity names no run chain") from None


class _VerifyGrant(ActivityInboundInterceptor):
    def __init__(self, next: ActivityInboundInterceptor, grants: TenantGrants, runs: GrantRuns) -> None:
        super().__init__(next)
        self._grants = grants
        self._runs = runs

    async def execute_activity(self, input: ExecuteActivityInput) -> Any:  # noqa: ANN401 - the activity's result
        info = activity.info()
        arg = input.args[0] if input.args else None
        try:
            if not isinstance(arg, TenantScoped):
                raise GrantRejected("an activity takes a TenantScoped input")
            chain = _read_chain(input)
            context = await self._grants.verify(
                arg.grant, workflow_id=info.workflow_id, workflow_type=info.workflow_type
            )
            await self._runs.claim(context, arg.grant, chain)
        except GrantRejected as exc:
            # The reason names the failed check; the grant's values (tenant, ids) stay out of logs and errors.
            logger.warning("tenant grant rejected", extra={"activity": info.activity_type, "reason": str(exc)})
            raise ApplicationError(str(exc), type=REJECTED, non_retryable=True) from None
        with use_tenant(context), bind_tenant(str(context.tenant_id)):
            return await self.next.execute_activity(input)
