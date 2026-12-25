"""Applying the edits of a plan version (issue #431, ADR-0025), on the queue whose workers hold ClickHouse. One per
edit: it applies every pending edit of the version up to its own, in order, so none waits for a workflow that was lost.
Two at once do the same work, and it counts once. Light: the API imports it to start it."""

from __future__ import annotations

from dataclasses import dataclass

from temporalio import workflow

with workflow.unsafe.imports_passed_through():
    from horizon.core.workflows.conventions import TenantScoped
    from horizon.core.workflows.projection_queue import (
        LOAD_ATTEMPT,
        LOAD_HEARTBEAT_TIMEOUT,
        LOAD_RETRY,
        LOAD_WINDOW,
    )

PLAN_EDITS_KIND = "plan-edits"  # the workflow's type and the `kind` of its id
PLAN_EDITS = "planning.edits.apply"


@dataclass(frozen=True, kw_only=True)
class PlanEditsInput(TenantScoped):
    plan_version_id: str
    seq: int


@workflow.defn(name=PLAN_EDITS_KIND)
class PlanEditsWorkflow:
    @workflow.run
    async def run(self, arg: PlanEditsInput) -> None:
        await workflow.execute_activity(
            PLAN_EDITS,
            arg,
            start_to_close_timeout=LOAD_ATTEMPT,
            schedule_to_close_timeout=LOAD_WINDOW,
            heartbeat_timeout=LOAD_HEARTBEAT_TIMEOUT,
            retry_policy=LOAD_RETRY,
        )
