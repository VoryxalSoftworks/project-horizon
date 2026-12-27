"""The daily audit workflow (08 §10; issue #213): seal the tenant's closed days, then check the last ones against
their digests. Then the addresses and browsers of events older than 6 months go (issue #498), and last the log's oldest
month, once it ended 5 years ago (issue #464).

The scheduler (ADR-0020) starts it once a day per tenant from the tenant's `daily-audit` row in `core.due_work`,
with a grant for its own id. It runs on the `horizon-audit` task queue, whose worker is the audit worker: the
database as `audit_rt` and the audit bucket's identity, so no other worker can read the log or write a digest.

The check runs even when the seal failed: a digest that is not one stops the seal, and the check is what names it.
The addresses go even when the seal or the check failed: the law's period does not wait for a repair, and a hold stops
them where evidence is needed. What failed still fails the workflow, once everything had its turn.

This module imports nothing heavy, so the scheduler can start the workflow: the activities are named here and
defined in `activities`, on the audit worker.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from temporalio import workflow
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from horizon.core.workflows.conventions import RETRY_POLICY, TenantScoped
    from horizon.modules.audit.domain.schedule import AUDIT_KIND

AUDIT_TASK_QUEUE = "horizon-audit"
SEAL = "audit.days.seal"
CHECK = "audit.days.check"
CLEAR = "audit.addresses.clear"
DROP_MONTH = "audit.months.drop"
ATTEMPT = timedelta(minutes=30)  # a check reads 35 days of the log and as many digests
WINDOW = timedelta(hours=2)  # per activity: waiting for a worker and retries included
DROP_WINDOW = timedelta(minutes=30)  # a call takes seconds; what is left goes the next day
AUDIT_BUDGET = 3 * WINDOW + DROP_WINDOW + timedelta(minutes=20)  # the grant's TTL


@dataclass(frozen=True, kw_only=True)
class AuditInput(TenantScoped):
    pass


@workflow.defn(name=AUDIT_KIND)
class DailyAuditWorkflow:
    @workflow.run
    async def run(self, arg: AuditInput) -> int:
        """The findings of the check."""
        clears = workflow.patched("audit-addresses")  # asked first: a run from before it goes on as it began
        failed: ActivityError | None = None
        found = 0
        try:
            await self._activity(SEAL, arg)
        except ActivityError as error:
            failed = error
        try:
            found = await self._activity(CHECK, arg)
        except ActivityError as error:
            if not clears:
                raise
            failed = failed or error
        if clears:
            try:
                await self._activity(CLEAR, arg)
            except ActivityError as error:
                failed = failed or error
        if workflow.patched("audit-months"):
            try:
                await workflow.execute_activity(
                    DROP_MONTH,
                    arg,
                    result_type=str,
                    start_to_close_timeout=timedelta(minutes=1),
                    schedule_to_close_timeout=DROP_WINDOW,
                    retry_policy=RETRY_POLICY,
                )
            except ActivityError as error:
                failed = failed or error
        if failed is not None:
            raise failed
        return found

    async def _activity(self, name: str, arg: AuditInput) -> int:
        result: int = await workflow.execute_activity(
            name,
            arg,
            result_type=int,
            start_to_close_timeout=ATTEMPT,
            schedule_to_close_timeout=WINDOW,
            retry_policy=RETRY_POLICY,
        )
        return result
