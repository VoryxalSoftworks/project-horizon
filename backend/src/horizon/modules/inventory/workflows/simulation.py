"""The policy simulation (issue #128). Its id names the simulation, so asking for one again starts nothing while it
runs. The replay runs on forecasting's compute queue, whose workers hold a tenant's history one at a time. Light: the
API imports it to start it."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError

with workflow.unsafe.imports_passed_through():
    from horizon.core.workflows.conventions import ACTIVITY_TIMEOUT, RETRY_POLICY, TenantScoped

SIMULATION_KIND = "policy-simulation"  # the workflow's type and the `kind` of its id
SIMULATE, FAIL = "inventory.simulation.run", "inventory.simulation.fail"
# Forecasting's queues, by name: its public interface needs the `ml` group. A test keeps them equal.
SIMULATION_TASK_QUEUE = "horizon-forecast"
SIMULATION_COMPUTE_QUEUE = "horizon-forecast-compute"
ATTEMPT = timedelta(minutes=30)
WINDOW = timedelta(hours=5)  # waiting for a compute worker included, as a forecast run waits
HEARTBEAT_TIMEOUT = timedelta(minutes=2)
FAIL_WINDOW = timedelta(minutes=10)
SIMULATION_BUDGET = WINDOW + FAIL_WINDOW + timedelta(minutes=5)
# About ten minutes of attempts: during a deploy, a worker of the version before may take the step and not have it.
RETRY = RetryPolicy(initial_interval=timedelta(seconds=5), maximum_interval=timedelta(minutes=5), maximum_attempts=8)
FAILED = "simulation_failed"  # the code of a failure that is not one of the platform's errors
CODES = frozenset(  # what a simulation says of its own failure; anything else is `FAILED`
    {"simulation_too_large", "run_without_inventory_policies", "run_not_found"}
)


@dataclass(frozen=True, kw_only=True)
class SimulationInput(TenantScoped):
    simulation_id: str
    compute_queue: str = SIMULATION_COMPUTE_QUEUE


@dataclass(frozen=True, kw_only=True)
class SimulationFailed(TenantScoped):
    simulation_id: str
    error_code: str


def failure_code(error: ActivityError) -> str:
    cause = error.cause
    if isinstance(cause, ApplicationError) and cause.type in CODES:
        return cause.type
    return FAILED


@workflow.defn(name=SIMULATION_KIND)
class PolicySimulationWorkflow:
    @workflow.run
    async def run(self, arg: SimulationInput) -> None:
        try:
            await workflow.execute_activity(
                SIMULATE,
                arg,
                task_queue=arg.compute_queue,
                start_to_close_timeout=ATTEMPT,
                schedule_to_close_timeout=WINDOW,
                heartbeat_timeout=HEARTBEAT_TIMEOUT,
                retry_policy=RETRY,
            )
        except ActivityError as error:
            failed = SimulationFailed(grant=arg.grant, simulation_id=arg.simulation_id, error_code=failure_code(error))
            await workflow.execute_activity(
                FAIL,
                failed,
                start_to_close_timeout=ACTIVITY_TIMEOUT,
                schedule_to_close_timeout=FAIL_WINDOW,
                retry_policy=RETRY_POLICY,
            )
