"""The mail of a tenant's notices (issue #115), on the queue of the notifications worker.

A new notice makes the tenant's `notification-mail` row of `core.due_work` due (a trigger, migration
`20261225_1200_notifications`), and the scheduler starts this workflow for it (`starter`). One runs per tenant at a
time and sends one mail at a time, so a tenant with many never takes the workers from the others. When the mail server
is down the run stops: what is due waits for the next look instead of using up its attempts at once.

This module imports nothing heavy, so the scheduler can start the workflow: the activities are named here and defined
in `activities`, on the worker.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from temporalio import workflow

with workflow.unsafe.imports_passed_through():
    from horizon.core.workflows.conventions import RETRY_POLICY, TenantScoped

NOTIFICATIONS_TASK_QUEUE = "horizon-notifications"
MAIL_KIND = "notification-mail"  # of the due work (the trigger writes it), the workflow's type and its id
MAIL_ITEM = "mail"  # the one item of the kind per tenant, and the workflow id's fixed key
DUE = "notifications.due"
SEND = "notifications.send"
PURGE = "notifications.purge"
SERVER_DOWN = "server_down"  # `Outcome.SERVER_DOWN`: a workflow does not import the application layer
MAX_BATCHES = 20
RUN_LIMIT = timedelta(minutes=15)  # a run starts no mail after this, so it ends within BUDGET
ACTIVITY_TIMEOUT = timedelta(minutes=2)
ACTIVITY_WINDOW = timedelta(minutes=5)  # one activity, its retries and the wait for a worker included
BUDGET = timedelta(minutes=30)  # the workflow's execution timeout, and its grant's TTL


@dataclass(frozen=True, kw_only=True)
class MailInput(TenantScoped):
    pass


@dataclass(frozen=True, kw_only=True)
class SendInput(TenantScoped):
    notice_id: str


@workflow.defn(name=MAIL_KIND)
class NotificationMailWorkflow:
    @workflow.run
    async def run(self, arg: MailInput) -> int:
        """Send the mail that is due, then delete the old notices. Returns how many mails it tried."""
        tried = await self._send_due(arg, workflow.now() + RUN_LIMIT)
        await self._run(PURGE, arg, int)
        return tried

    async def _send_due(self, arg: MailInput, deadline: datetime) -> int:
        """Try each mail that is due, until none is, the time is over or the mail server is down."""
        tried = 0
        for _ in range(MAX_BATCHES):
            ids = await self._run(DUE, arg, list[str])
            if not ids:
                break
            for notice_id in ids:
                if workflow.now() >= deadline:
                    return tried
                outcome = await self._run(SEND, SendInput(grant=arg.grant, notice_id=notice_id), str)
                tried += 1
                if outcome == SERVER_DOWN:
                    return tried
        return tried

    async def _run[Result](self, name: str, arg: TenantScoped, result: type[Result]) -> Result:
        done: Result = await workflow.execute_activity(
            name,
            arg,
            result_type=result,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
            schedule_to_close_timeout=ACTIVITY_WINDOW,
            retry_policy=RETRY_POLICY,
        )
        return done
