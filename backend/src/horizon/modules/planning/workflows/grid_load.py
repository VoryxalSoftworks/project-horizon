"""The load of a plan version for the grid (issue #414), on the queue whose workers hold ClickHouse. One runs at a time
per plan version; asked for again after it ended, it loads what is still missing. Light: the API imports it to start
it. A data scope needs the newest hierarchy versions also where there is no plan with them: `HierarchyLoadWorkflow`
loads one (issue #562)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from temporalio import workflow

with workflow.unsafe.imports_passed_through():
    from horizon.core.workflows.conventions import TenantScoped
    from horizon.core.workflows.projection_queue import (
        LOAD_ATTEMPT,
        LOAD_HEARTBEAT_TIMEOUT,
        LOAD_RETRY,
        LOAD_WINDOW,
    )

GRID_LOAD_KIND = "plan-grid-load"  # the workflow's type and the `kind` of its id
GRID_LOAD = "planning.grid.load"
HIERARCHY_LOAD_KIND = "hierarchy-load"
HIERARCHY_LOAD = "planning.hierarchy.load"
GRID_LOAD_BUDGET = LOAD_WINDOW + timedelta(minutes=5)


@dataclass(frozen=True, kw_only=True)
class GridLoadInput(TenantScoped):
    plan_version_id: str


@workflow.defn(name=GRID_LOAD_KIND)
class PlanGridLoadWorkflow:
    @workflow.run
    async def run(self, arg: GridLoadInput) -> None:
        await workflow.execute_activity(
            GRID_LOAD,
            arg,
            start_to_close_timeout=LOAD_ATTEMPT,
            schedule_to_close_timeout=LOAD_WINDOW,
            heartbeat_timeout=LOAD_HEARTBEAT_TIMEOUT,
            retry_policy=LOAD_RETRY,
        )


@dataclass(frozen=True, kw_only=True)
class HierarchyLoadInput(TenantScoped):
    hierarchy_version_id: str


@workflow.defn(name=HIERARCHY_LOAD_KIND)
class HierarchyLoadWorkflow:
    @workflow.run
    async def run(self, arg: HierarchyLoadInput) -> None:
        await workflow.execute_activity(
            HIERARCHY_LOAD,
            arg,
            start_to_close_timeout=LOAD_ATTEMPT,
            schedule_to_close_timeout=LOAD_WINDOW,
            heartbeat_timeout=LOAD_HEARTBEAT_TIMEOUT,
            retry_policy=LOAD_RETRY,
        )
