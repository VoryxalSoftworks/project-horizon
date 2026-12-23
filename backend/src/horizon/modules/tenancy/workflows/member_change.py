"""The member change workflow (issue #77, ADR-0023): make one change a tenant admin or an invitee asked for.

It runs on its own task queue, `horizon-identity`, whose worker alone holds the realm's members client. Its id names the
change (`t-<tenant>:member-change:<change id>`), so a change is made once. The input holds the change's id and nothing
else: no address or role enters a workflow's history.

This module imports nothing heavy, so the API can start the workflow: the activities are named here and defined in
`member_activities`, on the worker.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from temporalio import workflow
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from horizon.core.workflows.conventions import RETRY_POLICY, TenantScoped
    from horizon.modules.tenancy.domain.members import CHANGE_BUDGET

IDENTITY_TASK_QUEUE = "horizon-identity"
MEMBER_CHANGE_KIND = "member-change"  # the workflow's type and the `kind` of its id
APPLY, FAIL = "tenancy.member_change.apply", "tenancy.member_change.fail"
APPLY_ATTEMPT = timedelta(minutes=3)
APPLY_WINDOW = timedelta(minutes=30)  # waiting for a worker and retries included
FAIL_WINDOW = timedelta(minutes=20)


@dataclass(frozen=True, kw_only=True)
class MemberChangeInput(TenantScoped):
    change_id: str


@workflow.defn(name=MEMBER_CHANGE_KIND)
class MemberChangeWorkflow:
    @workflow.run
    async def run(self, arg: MemberChangeInput) -> str:
        """How the change ended: done or failed."""
        try:
            status: str = await workflow.execute_activity(
                APPLY,
                arg,
                result_type=str,
                start_to_close_timeout=APPLY_ATTEMPT,
                schedule_to_close_timeout=APPLY_WINDOW,
                retry_policy=RETRY_POLICY,
            )
        except ActivityError:
            status = await workflow.execute_activity(
                FAIL,
                arg,
                result_type=str,
                start_to_close_timeout=APPLY_ATTEMPT,
                schedule_to_close_timeout=FAIL_WINDOW,
                retry_policy=RETRY_POLICY,
            )
        return status


assert APPLY_WINDOW + FAIL_WINDOW < CHANGE_BUDGET, "the grant outlives the workflow"
