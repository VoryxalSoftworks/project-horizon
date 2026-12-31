"""Making the ClickHouse users of a new tenant (issue #608, ADR-0031), and starting it: the scheduler's side.

The provisioner makes the tenant's `clickhouse-users` row of `core.due_work` due, and the scheduler starts this workflow
with a grant for its own id. It runs on a queue whose worker reaches ClickHouse and holds the key of the passwords. The
id is the same for every start of a tenant (`reuse_id`): one runs at a time, and it may run again after it ended.

This module imports nothing heavy: the activity is named here and defined in `clickhouse_users_activities`.
"""

from __future__ import annotations

from datetime import timedelta

from temporalio import workflow
from temporalio.client import Client
from temporalio.common import RetryPolicy
from temporalio.exceptions import WorkflowAlreadyStartedError

with workflow.unsafe.imports_passed_through():
    from horizon.core.grants import TenantGrants
    from horizon.core.tenancy import TenantContext
    from horizon.core.workflows.conventions import TenantScoped, start_tenant_workflow
    from horizon.core.workflows.runs import StartedRuns
    from horizon.modules.tenancy.domain.clickhouse_users import USERS_ITEM, USERS_KIND

MAKE = "tenancy.clickhouse_users.make"
MAKE_ATTEMPT = timedelta(minutes=1)
MAKE_WINDOW = timedelta(minutes=30)  # about as long as a request for a tenant is tried
MAKE_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=2), backoff_coefficient=2.0, maximum_interval=timedelta(minutes=1)
)
USERS_BUDGET = MAKE_WINDOW + timedelta(minutes=10)  # the grant's TTL


@workflow.defn(name=USERS_KIND)
class ClickHouseUsersWorkflow:
    @workflow.run
    async def run(self, arg: TenantScoped) -> None:
        await workflow.execute_activity(
            MAKE,
            arg,
            start_to_close_timeout=MAKE_ATTEMPT,
            schedule_to_close_timeout=MAKE_WINDOW,
            retry_policy=MAKE_RETRY,
        )


async def start_due_clickhouse_users(
    client: Client, grants: TenantGrants, runs: StartedRuns, context: TenantContext, *, task_queue: str
) -> None:
    """The scheduler's starter for a `clickhouse-users` row, which goes with it: whoever still waits asks again."""
    try:
        await start_tenant_workflow(
            client,
            grants,
            runs,
            context,
            ClickHouseUsersWorkflow.run,
            lambda grant: TenantScoped(grant=grant),
            kind=USERS_KIND,
            key=USERS_ITEM,
            task_queue=task_queue,
            ttl=USERS_BUDGET,
            reuse_id=True,
        )
    except WorkflowAlreadyStartedError:  # the one that runs makes them
        pass
