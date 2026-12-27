"""The daily comparison of a tenant's list of members with the identity provider (issue #511, ADR-0023).

The scheduler (ADR-0020) starts it once a day per tenant from the tenant's `members-sync` row in `core.due_work`, with a
grant for its own id (`t-<tenant>:members-sync:<day>`). It runs on the identity worker's queue, which alone holds the
realm's members client. Its input holds the grant and nothing else: no address or role enters a workflow's history.

This module imports nothing heavy, so the scheduler can start the workflow: the activities are named here and defined in
`members_sync_activities`, on the worker.
"""

from __future__ import annotations

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from horizon.core.workflows.conventions import RETRY_POLICY, TenantScoped
    from horizon.modules.tenancy.domain.members_sync import SYNC_KIND

COMPARE, FAIL = "tenancy.members_sync.compare", "tenancy.members_sync.fail"
COMPARE_ATTEMPT = timedelta(minutes=10)
COMPARE_WINDOW = timedelta(hours=2)  # waiting for a worker and for its turn included
# Bounded by COMPARE_WINDOW, not by attempts: a comparison that finds no room gives its slot back, which is an attempt.
COMPARE_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=5), backoff_coefficient=2.0, maximum_interval=timedelta(minutes=5)
)
FAIL_WINDOW = timedelta(minutes=20)
SYNC_BUDGET = COMPARE_WINDOW + FAIL_WINDOW + timedelta(minutes=20)  # the grant's TTL


@workflow.defn(name=SYNC_KIND)
class MembersSyncWorkflow:
    @workflow.run
    async def run(self, arg: TenantScoped) -> str:
        """How the comparison ended. One that could not be made changed nothing, and the workflow fails."""
        try:
            outcome: str = await workflow.execute_activity(
                COMPARE,
                arg,
                result_type=str,
                start_to_close_timeout=COMPARE_ATTEMPT,
                schedule_to_close_timeout=COMPARE_WINDOW,
                retry_policy=COMPARE_RETRY,
            )
        except ActivityError:
            await workflow.execute_activity(
                FAIL,
                arg,
                start_to_close_timeout=timedelta(minutes=1),
                schedule_to_close_timeout=FAIL_WINDOW,
                retry_policy=RETRY_POLICY,
            )
            raise
        return outcome
