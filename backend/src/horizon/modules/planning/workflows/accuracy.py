"""The daily comparison of a tenant's frozen plans with what was sold (issue #32, 05-planning-engine §6), started by the
scheduler from the tenant's `plan-accuracy` row, on the queue whose workers hold ClickHouse. One workflow per day.
Light: the scheduler imports it to start it."""

from __future__ import annotations

from datetime import timedelta

from temporalio import workflow

with workflow.unsafe.imports_passed_through():
    from horizon.core.workflows.conventions import RETRY_POLICY, TenantScoped
    from horizon.core.workflows.projection_queue import LOAD_HEARTBEAT_TIMEOUT
    from horizon.modules.planning.domain.fva import ACCURACY_KIND

MEASURE_PLANS = "planning.plans.measure"
ATTEMPT = timedelta(hours=8)
WINDOW = timedelta(hours=20)  # waiting for a worker included; what is left then goes in the next day's pass
ACCURACY_BUDGET = WINDOW + timedelta(minutes=20)  # the grant's TTL


@workflow.defn(name=ACCURACY_KIND)
class PlanAccuracyWorkflow:
    @workflow.run
    async def run(self, arg: TenantScoped) -> int:
        """The plans measured."""
        measured: int = await workflow.execute_activity(
            MEASURE_PLANS,
            arg,
            result_type=int,
            start_to_close_timeout=ATTEMPT,
            schedule_to_close_timeout=WINDOW,
            heartbeat_timeout=LOAD_HEARTBEAT_TIMEOUT,
            retry_policy=RETRY_POLICY,
        )
        return measured
