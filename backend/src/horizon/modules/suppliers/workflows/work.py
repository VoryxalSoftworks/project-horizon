"""The two workflows of the module, one of each per tenant at a time (issue #145). `SupplierAccessWorkflow` sees to the
accounts of suppliers' people on the identity worker's queue; `SupplierCopiesWorkflow` writes copies on the queue whose
workers hold ClickHouse. Their input is the grant alone: no address, id or number enters a workflow's history.

Light: the scheduler imports this module to start them."""

from __future__ import annotations

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from horizon.core.workflows.conventions import ACTIVITY_TIMEOUT, RETRY_POLICY, TenantScoped
    from horizon.core.workflows.projection_queue import LOAD_HEARTBEAT_TIMEOUT, LOAD_RETRY
    from horizon.modules.suppliers.domain.work import ACCESS_KIND, COPIES_KIND

SEE_TO_PEOPLE = "suppliers.people.see_to"
PREPARE, GIVE_UP = "suppliers.copies.prepare", "suppliers.copies.give_up"
PEOPLE_ATTEMPT = timedelta(minutes=5)
PEOPLE_WINDOW = timedelta(minutes=30)
PEOPLE_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=5), backoff_coefficient=2.0, maximum_interval=timedelta(minutes=2)
)
COPY_ATTEMPT = timedelta(minutes=10)
COPY_WINDOW = timedelta(minutes=30)  # one copy, retries and waiting for a worker included
RUNS = 100  # rounds of one workflow; what is left goes to the next one
WORK_BUDGET = timedelta(hours=6)  # a workflow's whole time, and its grant's


@workflow.defn(name=ACCESS_KIND)
class SupplierAccessWorkflow:
    @workflow.run
    async def run(self, arg: TenantScoped) -> None:
        for _ in range(RUNS):
            more: bool = await workflow.execute_activity(
                SEE_TO_PEOPLE,
                arg,
                result_type=bool,
                start_to_close_timeout=PEOPLE_ATTEMPT,
                schedule_to_close_timeout=PEOPLE_WINDOW,
                retry_policy=PEOPLE_RETRY,
            )
            if not more:
                return


@workflow.defn(name=COPIES_KIND)
class SupplierCopiesWorkflow:
    @workflow.run
    async def run(self, arg: TenantScoped) -> None:
        for _ in range(RUNS):
            try:
                more: bool = await workflow.execute_activity(
                    PREPARE,
                    arg,
                    result_type=bool,
                    start_to_close_timeout=COPY_ATTEMPT,
                    schedule_to_close_timeout=COPY_WINDOW,
                    heartbeat_timeout=LOAD_HEARTBEAT_TIMEOUT,
                    retry_policy=LOAD_RETRY,
                )
            except ActivityError:
                await workflow.execute_activity(
                    GIVE_UP, arg, start_to_close_timeout=ACTIVITY_TIMEOUT, retry_policy=RETRY_POLICY
                )
                more = True
            if not more:
                return
