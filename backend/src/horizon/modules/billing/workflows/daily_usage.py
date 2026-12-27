"""The daily usage workflow (issues #113 and #319): count each meter for the day that ended and record it.

The scheduler (ADR-0020) starts it once a day per tenant from the tenant's `daily-usage` row in `core.due_work`,
with a grant for its own id (`t-<tenant>:daily-usage:<day>`), so a day is counted by one workflow. It runs on the
`horizon-billing` task queue. Activities take the tenant from the verified grant, never from the input.

This module imports nothing heavy, so the scheduler can start the workflow: the activity is named here and defined
in `activities`, on the worker.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from horizon.core.workflows.conventions import RETRY_POLICY, TenantScoped

BILLING_TASK_QUEUE = "horizon-billing"
USAGE_KIND = "daily-usage"  # the workflow's type and the `kind` of its id
RECORD = "billing.usage.record"  # active series
RECORD_SEATS = "billing.usage.record_seats"
RECORD_STORAGE = "billing.usage.record_storage"
EXPIRE = "billing.usage.expire"
RECORD_ATTEMPT = timedelta(minutes=10)  # a count is one ClickHouse query under the interactive profile
STORAGE_ATTEMPT = timedelta(hours=1)  # a million objects are about a minute of listing; one that stops goes on
STORAGE_HEARTBEAT = timedelta(minutes=10)  # ClickHouse's counts and a page of the listing, with the stores' own retries
RECORD_WINDOW = timedelta(hours=2)  # of each count, which run side by side; waiting for a worker included
# Bounded by RECORD_WINDOW, not by attempts: a day that is not counted has no record for good, so a store that is away
# for minutes must not lose it.
COUNT_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=1), backoff_coefficient=2.0, maximum_interval=timedelta(minutes=5)
)
EXPIRE_WINDOW = timedelta(minutes=30)  # a call takes seconds; what is left goes the next day
USAGE_BUDGET = RECORD_WINDOW + EXPIRE_WINDOW + timedelta(minutes=20)  # the grant's TTL


@dataclass(frozen=True, kw_only=True)
class UsageInput(TenantScoped):
    day: str  # ISO date: the UTC day counted


@workflow.defn(name=USAGE_KIND)
class DailyUsageWorkflow:
    @workflow.run
    async def run(self, arg: UsageInput) -> int:
        """The day's active series record. A count that fails leaves its meter without a record and stops no other.
        Usage past its retention goes also when a count failed (issue #464)."""
        counts = [self._count(RECORD, arg)]
        if workflow.patched("seats-storage"):
            counts += [
                self._count(RECORD_SEATS, arg),
                self._count(RECORD_STORAGE, arg, attempt=STORAGE_ATTEMPT, heartbeat=STORAGE_HEARTBEAT),
            ]
        results = await asyncio.gather(*counts)
        failed = next((result for result in results if isinstance(result, ActivityError)), None)
        if workflow.patched("usage-retention"):
            try:
                await workflow.execute_activity(
                    EXPIRE,
                    arg,
                    result_type=int,
                    start_to_close_timeout=timedelta(minutes=1),
                    schedule_to_close_timeout=EXPIRE_WINDOW,
                    retry_policy=RETRY_POLICY,
                )
            except ActivityError as error:
                failed = failed or error
        if failed is not None:
            raise failed
        recorded = results[0]
        assert isinstance(recorded, int)  # nothing failed
        return recorded

    async def _count(
        self, name: str, arg: UsageInput, *, attempt: timedelta = RECORD_ATTEMPT, heartbeat: timedelta | None = None
    ) -> int | ActivityError:
        """The meter's record of the day, or why it has none."""
        try:
            recorded: int = await workflow.execute_activity(
                name,
                arg,
                result_type=int,
                start_to_close_timeout=attempt,
                schedule_to_close_timeout=RECORD_WINDOW,
                heartbeat_timeout=heartbeat,
                retry_policy=COUNT_RETRY,
            )
        except ActivityError as error:
            return error
        return recorded
