"""The daily usage workflow (issue #113): count each meter for the day that ended and record it.

The scheduler (ADR-0020) starts it once a day per tenant from the tenant's `daily-usage` row in `core.due_work`,
with a grant for its own id (`t-<tenant>:daily-usage:<day>`), so a day is counted by one workflow. It runs on the
`horizon-billing` task queue. Activities take the tenant from the verified grant, never from the input.

This module imports nothing heavy, so the scheduler can start the workflow: the activity is named here and defined
in `activities`, on the worker.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from temporalio import workflow

with workflow.unsafe.imports_passed_through():
    from horizon.core.workflows.conventions import RETRY_POLICY, TenantScoped

BILLING_TASK_QUEUE = "horizon-billing"
USAGE_KIND = "daily-usage"  # the workflow's type and the `kind` of its id
RECORD = "billing.usage.record"
RECORD_ATTEMPT = timedelta(minutes=10)  # a count is one ClickHouse query under the interactive profile
RECORD_WINDOW = timedelta(hours=2)  # waiting for a worker included
USAGE_BUDGET = RECORD_WINDOW + timedelta(minutes=20)  # the grant's TTL


@dataclass(frozen=True, kw_only=True)
class UsageInput(TenantScoped):
    day: str  # ISO date: the UTC day counted


@workflow.defn(name=USAGE_KIND)
class DailyUsageWorkflow:
    @workflow.run
    async def run(self, arg: UsageInput) -> int:
        """The day's active series record."""
        recorded: int = await workflow.execute_activity(
            RECORD,
            arg,
            result_type=int,
            start_to_close_timeout=RECORD_ATTEMPT,
            schedule_to_close_timeout=RECORD_WINDOW,
            retry_policy=RETRY_POLICY,
        )
        return recorded
