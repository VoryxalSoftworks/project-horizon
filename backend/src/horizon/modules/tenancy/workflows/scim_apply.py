"""The workflow that ends and gives back the access of the people a tenant's directory provisions (issue #134,
ADR-0033). One per tenant at a time, on the identity worker's queue, so a tenant with many changes leaves room for the
others between its batches. Its input holds the grant and nothing else: no address or id enters a workflow's history.

This module imports nothing heavy, so the scheduler can start the workflow: the activity is named here and defined in
`scim_apply_activities`, on the worker.
"""

from __future__ import annotations

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from horizon.core.workflows.conventions import TenantScoped
    from horizon.modules.tenancy.domain.scim import SCIM_KIND

APPLY = "tenancy.scim.apply"
APPLY_ATTEMPT = timedelta(minutes=8)
APPLY_WINDOW = timedelta(minutes=30)  # one batch, waiting for a worker and retries included
RUNS = 60  # batches of one workflow: more than every person a tenant can have. What is left goes to the next one
APPLY_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=5), backoff_coefficient=2.0, maximum_interval=timedelta(minutes=2)
)
SCIM_BUDGET = timedelta(hours=2)  # the workflow's whole time, and the grant's


@workflow.defn(name=SCIM_KIND)
class ScimApplyWorkflow:
    @workflow.run
    async def run(self, arg: TenantScoped) -> None:
        for _ in range(RUNS):
            more: bool = await workflow.execute_activity(
                APPLY,
                arg,
                result_type=bool,
                start_to_close_timeout=APPLY_ATTEMPT,
                schedule_to_close_timeout=APPLY_WINDOW,
                retry_policy=APPLY_RETRY,
            )
            if not more:
                return
