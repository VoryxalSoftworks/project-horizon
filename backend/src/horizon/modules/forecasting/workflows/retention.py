"""Operating the projections (issue #281): the weekly retention pass and the re-drive of one run's load. Both run
on the projection queue (`horizon-projection-load`), whose workers hold ClickHouse.

- `ProjectionRetentionWorkflow`: started by the scheduler (ADR-0020) from the tenant's `projection-retention` row,
  with a grant for its own id (`t-<tenant>:projection-retention:<day>`), so a week is pruned by one workflow.
- `ProjectionRedriveWorkflow`: started by `admin projection-redrive` for one run (`t-<tenant>:projection-redrive:
  <run>.<time>`): the run's load once more, idempotent (`application.projections`).

Activities take the tenant from the verified grant, never from the input. This module imports nothing heavy, so
the scheduler and the operator command can start the workflows: the activities are defined in `projection`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from temporalio import workflow

with workflow.unsafe.imports_passed_through():
    from horizon.core.workflows.conventions import RETRY_POLICY, TenantScoped
    from horizon.modules.forecasting.domain.retention import RETENTION_KIND
    from horizon.modules.forecasting.workflows.forecast_run import ProjectInput
    from horizon.modules.forecasting.workflows.run_input import LOAD_ATTEMPT, LOAD_HEARTBEAT_TIMEOUT, LOAD_WINDOW

PRUNE = "forecasting.projections.prune"
REDRIVE = "forecasting.projections.redrive"
REDRIVE_KIND = "projection-redrive"
PRUNE_ATTEMPT = timedelta(minutes=30)  # a few deletes of at most 500 runs, each under the batch profile's 10 min
PRUNE_WINDOW = timedelta(hours=4)  # waiting for a worker included
RETENTION_BUDGET = PRUNE_WINDOW + timedelta(minutes=20)  # the grant's TTL
REDRIVE_BUDGET = LOAD_WINDOW + timedelta(minutes=20)


@dataclass(frozen=True, kw_only=True)
class RetentionInput(TenantScoped):
    now: str  # ISO date-time: the pass's reference time, its due time


@workflow.defn(name=RETENTION_KIND)
class ProjectionRetentionWorkflow:
    @workflow.run
    async def run(self, arg: RetentionInput) -> int:
        """The runs pruned."""
        pruned: int = await workflow.execute_activity(
            PRUNE,
            arg,
            result_type=int,
            start_to_close_timeout=PRUNE_ATTEMPT,
            schedule_to_close_timeout=PRUNE_WINDOW,
            retry_policy=RETRY_POLICY,
        )
        return pruned


@workflow.defn(name=REDRIVE_KIND)
class ProjectionRedriveWorkflow:
    @workflow.run
    async def run(self, arg: ProjectInput) -> int:
        """The forecast rows of the run, loaded and checked."""
        loaded: int = await workflow.execute_activity(
            REDRIVE,
            arg,
            result_type=int,
            start_to_close_timeout=LOAD_ATTEMPT,
            schedule_to_close_timeout=LOAD_WINDOW,
            heartbeat_timeout=LOAD_HEARTBEAT_TIMEOUT,
            retry_policy=RETRY_POLICY,
        )
        return loaded
