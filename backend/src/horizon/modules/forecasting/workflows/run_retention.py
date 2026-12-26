"""The weekly retention pass of forecast runs (issue #463), started by the scheduler from the tenant's
`run-retention` row, on the queue whose workers hold ClickHouse. One workflow per week. Light: the scheduler
imports it to start it."""

from __future__ import annotations

from datetime import timedelta

from temporalio import workflow

with workflow.unsafe.imports_passed_through():
    from horizon.core.workflows.conventions import RETRY_POLICY, TenantScoped
    from horizon.core.workflows.projection_queue import LOAD_HEARTBEAT_TIMEOUT
    from horizon.modules.forecasting.domain.run_retention import RUN_RETENTION_KIND

EXPIRE_RUNS = "forecasting.runs.expire"
ATTEMPT = timedelta(hours=2)
WINDOW = timedelta(hours=8)  # waiting for a worker included; what is left then goes in the next week's pass
RUN_RETENTION_BUDGET = WINDOW + timedelta(minutes=20)  # the grant's TTL


@workflow.defn(name=RUN_RETENTION_KIND)
class RunRetentionWorkflow:
    @workflow.run
    async def run(self, arg: TenantScoped) -> int:
        """The forecast runs deleted."""
        expired: int = await workflow.execute_activity(
            EXPIRE_RUNS,
            arg,
            result_type=int,
            start_to_close_timeout=ATTEMPT,
            schedule_to_close_timeout=WINDOW,
            heartbeat_timeout=LOAD_HEARTBEAT_TIMEOUT,
            retry_policy=RETRY_POLICY,
        )
        return expired
