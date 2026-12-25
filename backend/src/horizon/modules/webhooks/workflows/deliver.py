"""The webhook deliveries of a tenant (issue #133), on the queue of the webhooks worker.

A new delivery makes the tenant's `webhook-delivery` row of `core.due_work` due (a trigger, migration
`20261225_1600_webhooks`), and the scheduler starts this workflow for it (`starter`). One runs per tenant at a time and
sends one request at a time, so a tenant with slow endpoints never takes the worker from the others. An endpoint that
does not answer, or whose attempt breaks, loses its turn for the rest of the run, so it holds up the tenant's
others only once.

This module imports nothing heavy, so the scheduler can start the workflow: the activities are named here and defined
in `activities`, on the worker.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from horizon.core.workflows.conventions import RETRY_POLICY, TenantScoped
    from horizon.core.workflows.outbox_dispatch import rejected

WEBHOOKS_TASK_QUEUE = "horizon-webhooks"
WEBHOOK_KIND = "webhook-delivery"  # of the due work (the trigger writes it), the workflow's type and its id
WEBHOOK_ITEM = "deliveries"  # the one item of the kind per tenant, and the workflow id's fixed key
DUE = "webhooks.due"
SEND = "webhooks.send"
PURGE = "webhooks.purge"
NO_ANSWER = "no_answer"  # `Outcome.NO_ANSWER`: a workflow does not import the application layer
MAX_BATCHES = 20
RUN_LIMIT = timedelta(minutes=15)  # a run sends nothing after this, so it ends within BUDGET
ACTIVITY_TIMEOUT = timedelta(minutes=2)
ACTIVITY_WINDOW = timedelta(minutes=5)  # one activity, its retries and the wait for a worker included
SEND_RETRIES = replace(RETRY_POLICY, maximum_attempts=3)  # then the endpoint loses its turn until the next run
BUDGET = timedelta(minutes=30)  # the workflow's execution timeout, and its grant's TTL


@dataclass(frozen=True, kw_only=True)
class DeliverInput(TenantScoped):
    pass


@dataclass(frozen=True, kw_only=True)
class DueInput(TenantScoped):
    without: list[str] = field(default_factory=list)  # endpoints that lost their turn


@dataclass(frozen=True, kw_only=True)
class SendInput(TenantScoped):
    delivery_id: str


@dataclass(frozen=True)
class DueItem:
    delivery_id: str
    webhook_id: str


@workflow.defn(name=WEBHOOK_KIND)
class WebhookDeliveryWorkflow:
    @workflow.run
    async def run(self, arg: DeliverInput) -> int:
        """Send what is due, then delete the old log. Returns how many deliveries it tried."""
        tried = await self._send_due(arg, workflow.now() + RUN_LIMIT)
        await self._run(PURGE, arg, int)
        return tried

    async def _send_due(self, arg: DeliverInput, deadline: datetime) -> int:
        tried, silent = 0, list[str]()
        for _ in range(MAX_BATCHES):
            items = await self._run(DUE, DueInput(grant=arg.grant, without=silent), list[DueItem])
            if not items:
                break
            for item in items:
                if workflow.now() >= deadline:
                    return tried
                if item.webhook_id in silent:
                    continue
                send = SendInput(grant=arg.grant, delivery_id=item.delivery_id)
                try:
                    outcome = await self._run(SEND, send, str, SEND_RETRIES)
                except ActivityError as error:  # its secret does not open, say: the others still get theirs
                    if rejected(error):  # the run's fault, not the endpoint's
                        raise
                    workflow.logger.warning("webhook delivery not attempted")
                    outcome = NO_ANSWER
                tried += 1
                if outcome == NO_ANSWER:
                    silent.append(item.webhook_id)
        return tried

    async def _run[Result](
        self, name: str, arg: TenantScoped, result: type[Result], retries: RetryPolicy = RETRY_POLICY
    ) -> Result:
        done: Result = await workflow.execute_activity(
            name,
            arg,
            result_type=result,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
            schedule_to_close_timeout=ACTIVITY_WINDOW,
            retry_policy=retries,
        )
        return done
