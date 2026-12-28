"""The freeze of a published plan version as its first period begins (issue #32, 05-planning-engine §2), started by the
scheduler from the version's `plan-freeze` row. Light: the scheduler imports it to start it."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from temporalio import workflow

with workflow.unsafe.imports_passed_through():
    from horizon.core.workflows.conventions import RETRY_POLICY, TenantScoped
    from horizon.modules.planning.domain.fva import FREEZE_KIND

FREEZE_PLAN = "planning.plans.freeze"
WINDOW = timedelta(minutes=50)  # the scheduler starts another an hour later


@dataclass(frozen=True, kw_only=True)
class PlanFreezeInput(TenantScoped):
    plan_version_id: str


@workflow.defn(name=FREEZE_KIND)
class PlanFreezeWorkflow:
    @workflow.run
    async def run(self, arg: PlanFreezeInput) -> bool:
        """Whether it froze the version."""
        frozen: bool = await workflow.execute_activity(
            FREEZE_PLAN,
            arg,
            result_type=bool,
            start_to_close_timeout=timedelta(minutes=1),
            schedule_to_close_timeout=WINDOW,
            retry_policy=RETRY_POLICY,
        )
        return frozen
