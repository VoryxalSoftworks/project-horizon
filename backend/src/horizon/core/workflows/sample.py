"""The sample workflow: the conventions end to end, with no business logic.

The starter issues a grant for the workflow and puts it in the input; the workflow passes the input to its
activity; the worker's interceptor verifies the grant and binds the tenant, and the activity returns a result
that names the tenant it was bound to.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from temporalio import activity, workflow
from temporalio.exceptions import ApplicationError

with workflow.unsafe.imports_passed_through():
    from horizon.core.auditing import not_audited
    from horizon.core.tenancy import current_tenant
    from horizon.core.workflows.conventions import ACTIVITY_TIMEOUT, RETRY_POLICY, TenantScoped

logger = logging.getLogger("horizon.workflows.sample")


@dataclass(frozen=True, kw_only=True)
class SampleInput(TenantScoped):
    subject: str


@dataclass(frozen=True)
class SampleResult:
    tenant_id: str
    greeting: str


@activity.defn(name="sample.greet")
@not_audited("it changes nothing")
async def greet(arg: SampleInput) -> SampleResult:
    context = current_tenant()  # bound by the interceptor from the verified grant
    if context is None:  # not an assert: `python -O` would drop it
        raise ApplicationError("no tenant context: activities run behind TenantGrantInterceptor", non_retryable=True)
    logger.info("greeting", extra={"subject_length": len(arg.subject)})  # never the value itself
    return SampleResult(tenant_id=str(context.tenant_id), greeting=f"hello, {arg.subject}")


@workflow.defn(name="sample")
class SampleWorkflow:
    @workflow.run
    async def run(self, arg: SampleInput) -> SampleResult:
        return await workflow.execute_activity(
            greet, arg, start_to_close_timeout=ACTIVITY_TIMEOUT, retry_policy=RETRY_POLICY
        )
