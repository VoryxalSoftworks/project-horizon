"""The sample workflow: the conventions end to end, with no business logic.

The starter puts the tenant in the input, the id and the search attribute; the workflow passes the input to
its activity; the activity binds the tenant to every log line it writes and returns a result that names it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from temporalio import activity, workflow

from horizon.core.workflows.conventions import ACTIVITY_TIMEOUT, RETRY_POLICY, TenantScoped

with workflow.unsafe.imports_passed_through():
    from horizon.core.logging import bind_tenant

logger = logging.getLogger("horizon.workflows.sample")


@dataclass(frozen=True, kw_only=True)
class SampleInput(TenantScoped):
    subject: str


@dataclass(frozen=True)
class SampleResult:
    tenant_id: str
    greeting: str


@activity.defn(name="sample.greet")
async def greet(arg: SampleInput) -> str:
    with bind_tenant(arg.tenant_id):
        logger.info("greeting", extra={"subject_length": len(arg.subject)})  # never the value itself
        return f"hello, {arg.subject}"


@workflow.defn(name="sample")
class SampleWorkflow:
    @workflow.run
    async def run(self, arg: SampleInput) -> SampleResult:
        greeting = await workflow.execute_activity(
            greet, arg, start_to_close_timeout=ACTIVITY_TIMEOUT, retry_policy=RETRY_POLICY
        )
        return SampleResult(tenant_id=arg.tenant_id, greeting=greeting)
