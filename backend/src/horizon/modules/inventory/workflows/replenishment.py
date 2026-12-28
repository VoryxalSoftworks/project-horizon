"""The purchase calculation (issue #46), on the queue whose workers hold ClickHouse. Its id names the calculation, so
asking for one again starts nothing while it runs. Light: the API imports it to start it."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from temporalio import workflow
from temporalio.exceptions import ActivityError, ApplicationError

with workflow.unsafe.imports_passed_through():
    from horizon.core.workflows.conventions import ACTIVITY_TIMEOUT, RETRY_POLICY, TenantScoped
    from horizon.core.workflows.projection_queue import (
        LOAD_ATTEMPT,
        LOAD_HEARTBEAT_TIMEOUT,
        LOAD_RETRY,
        LOAD_WINDOW,
    )

REPLENISHMENT_KIND = "replenishment"  # the workflow's type and the `kind` of its id
CALCULATE, FAIL = "inventory.replenishment.calculate", "inventory.replenishment.fail"
FAIL_WINDOW = timedelta(minutes=10)
REPLENISHMENT_BUDGET = LOAD_WINDOW + FAIL_WINDOW + timedelta(minutes=5)
FAILED = "calculation_failed"  # the code of a failure that is not one of the platform's errors
CODES = frozenset(  # what a calculation says of its own failure; anything else is `FAILED`
    {
        "inventory_balances_missing",
        "inventory_balances_old",
        "plan_without_locations",
        "run_without_inventory_policies",
    }
)


@dataclass(frozen=True, kw_only=True)
class ReplenishmentInput(TenantScoped):
    calculation_id: str


@dataclass(frozen=True, kw_only=True)
class ReplenishmentFailed(TenantScoped):
    calculation_id: str
    error_code: str


def failure_code(error: ActivityError) -> str:
    cause = error.cause
    if isinstance(cause, ApplicationError) and cause.type in CODES:
        return cause.type
    return FAILED


@workflow.defn(name=REPLENISHMENT_KIND)
class ReplenishmentWorkflow:
    @workflow.run
    async def run(self, arg: ReplenishmentInput) -> None:
        try:
            await workflow.execute_activity(
                CALCULATE,
                arg,
                start_to_close_timeout=LOAD_ATTEMPT,
                schedule_to_close_timeout=LOAD_WINDOW,
                heartbeat_timeout=LOAD_HEARTBEAT_TIMEOUT,
                retry_policy=LOAD_RETRY,
            )
        except ActivityError as error:
            failed = ReplenishmentFailed(
                grant=arg.grant, calculation_id=arg.calculation_id, error_code=failure_code(error)
            )
            await workflow.execute_activity(
                FAIL,
                failed,
                start_to_close_timeout=ACTIVITY_TIMEOUT,
                schedule_to_close_timeout=FAIL_WINDOW,
                retry_policy=RETRY_POLICY,
            )
