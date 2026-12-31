"""Opening the numbers in ClickHouse for a support access (issue #596, ADR-0034), and starting it: the scheduler's side.

The approval of an access makes its `support-keys` row of `core.due_work` due, and the scheduler starts this workflow
with a grant for its own id. It copies the hashes of the access's keys, once. When it cannot, the numbers stay closed.

This module imports nothing heavy: the activity is named here and defined in `support_keys_activities`.
"""

from __future__ import annotations

from dataclasses import dataclass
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
    from horizon.modules.tenancy.domain.support_access import KEYS_KIND, MAX_HOURS

COPY = "tenancy.support_keys.copy"
COPY_ATTEMPT = timedelta(minutes=1)
COPY_WINDOW = timedelta(hours=MAX_HOURS)  # as long as an access may last: an attempt after its end copies nothing
COPY_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=2), backoff_coefficient=2.0, maximum_interval=timedelta(minutes=1)
)
KEYS_BUDGET = COPY_WINDOW + timedelta(minutes=10)  # the grant's TTL


@dataclass(frozen=True, kw_only=True)
class SupportKeysInput(TenantScoped):
    access_id: str


@workflow.defn(name=KEYS_KIND)
class SupportKeysWorkflow:
    @workflow.run
    async def run(self, arg: SupportKeysInput) -> None:
        await workflow.execute_activity(
            COPY,
            arg,
            start_to_close_timeout=COPY_ATTEMPT,
            schedule_to_close_timeout=COPY_WINDOW,
            retry_policy=COPY_RETRY,
        )


async def start_due_support_keys(
    client: Client,
    grants: TenantGrants,
    runs: StartedRuns,
    context: TenantContext,
    access_id: str,
    *,
    task_queue: str,
) -> None:
    """The scheduler's starter for a `support-keys` row, which goes with it."""
    try:
        await start_tenant_workflow(
            client,
            grants,
            runs,
            context,
            SupportKeysWorkflow.run,
            lambda grant: SupportKeysInput(grant=grant, access_id=access_id),
            kind=KEYS_KIND,
            key=access_id,
            task_queue=task_queue,
            ttl=KEYS_BUDGET,
        )
    except WorkflowAlreadyStartedError:  # an access is opened once
        pass
