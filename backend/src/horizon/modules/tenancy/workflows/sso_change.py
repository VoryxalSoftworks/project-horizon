"""The workflow that makes what a tenant's rows ask for in its sign-in (issue #37, ADR-0032): domains to check or
remove, and the connection. It runs on the identity worker's queue. Its input holds the grant and nothing else: no secret,
address or group enters a workflow's history.

This module imports nothing heavy, so the API can start the workflow: the activities are named here and defined in
`sso_activities`, on the worker.
"""

from __future__ import annotations

from datetime import timedelta

from temporalio import workflow
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from horizon.core.workflows.conventions import RETRY_POLICY, TenantScoped
    from horizon.modules.tenancy.domain.sso import SSO_BUDGET

SSO_CHANGE_KIND = "sso-change"
APPLY, FAIL = "tenancy.sso_change.apply", "tenancy.sso_change.fail"
APPLY_ATTEMPT = timedelta(minutes=8)
APPLY_WINDOW = timedelta(minutes=30)  # waiting for a worker and retries included
FAIL_WINDOW = timedelta(minutes=20)


@workflow.defn(name=SSO_CHANGE_KIND)
class SsoChangeWorkflow:
    @workflow.run
    async def run(self, arg: TenantScoped) -> None:
        try:
            await workflow.execute_activity(
                APPLY,
                arg,
                start_to_close_timeout=APPLY_ATTEMPT,
                schedule_to_close_timeout=APPLY_WINDOW,
                retry_policy=RETRY_POLICY,
            )
        except ActivityError:
            await workflow.execute_activity(
                FAIL,
                arg,
                start_to_close_timeout=timedelta(minutes=1),
                schedule_to_close_timeout=FAIL_WINDOW,
                retry_policy=RETRY_POLICY,
            )


assert APPLY_WINDOW + FAIL_WINDOW < SSO_BUDGET, "the grant outlives the workflow"
