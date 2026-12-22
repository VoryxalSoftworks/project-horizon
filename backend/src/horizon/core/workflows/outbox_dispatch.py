"""Delivery of outbox events (02-data-platform §5, ADR-0020, issue #271).

- **When.** Writing an event makes the tenant's `('outbox-dispatch', 'events')` row of `core.due_work` due now: a
  trigger on `core.outbox` writes it (migration `20261216_1500_outbox_dispatch`). The scheduler takes the row.
- **Start.** The starter runs in the scheduler (the API's role) in the tenant's context. It reads the age of the
  tenant's oldest pending event (the dispatch lag) and of its oldest delivered one:
  - pending events: it starts `OutboxDispatchWorkflow` and looks again a minute later. The workflow's id is fixed
    per tenant (`reuse_id`), so one dispatcher per tenant runs at a time and the tenant's events go in order; a
    start while it runs is refused, and the next look tries again;
  - only delivered events older than `RETENTION`: it starts the workflow for its purge;
  - neither: the row goes. An event written meanwhile has moved the row's due time, so the row stays.
- **Delivery.** The workflow reads the tenant's pending events oldest first, `BATCH` at a time and at most
  `MAX_BATCHES` a run, as ids only. For each it runs `outbox.deliver`, which reads the event in the tenant's
  context, runs every consumer of its topic and marks it delivered. A consumer that raises is retried by Temporal
  (`DELIVERY_RETRY`); only this tenant's workflow waits. Once retries run out:
  - a refusal (a non-retryable `ApplicationError`): the event is parked at once (`outbox.park`): kept, counted,
    not delivered again, and the next event goes on;
  - any other failure (a dependency down): the run counts it on the event (`outbox.failed`) and stops, leaving the
    event pending in its place, and the next look starts a new run. An outage thus holds the tenant's events in
    order instead of parking them one after another. After `MAX_FAILED_RUNS` failed runs (about an hour) the
    event is parked and the next one goes on.
  A rejected grant or a cancelled run fails the run and parks nothing. A run starts no delivery after `RUN_LIMIT`,
  and a delivery takes at most `DELIVERY_WINDOW`, so a run ends within its 30-minute budget instead of being cut
  off while an activity still delivers.
- **Purge.** Each run ends with `outbox.purge`: delivered events older than `RETENTION`, and consumers' records of
  the same age, `PURGE_BATCH` rows per statement and at most `MAX_PURGE_STATEMENTS` statements of each. A record of
  an event that is not delivered (pending or parked) is kept: re-driving a parked event must not repeat an effect.
- **Re-drive.** Once the cause is fixed, an operator makes a tenant's parked events pending again (`redrive_parked`,
  issue #303): in their old place, with their retries starting over, and the dispatcher due.

The activities run as `worker_rt` (`NOBYPASSRLS`) in the grant's tenant context. Order is creation order per
tenant: two transactions of one tenant that commit out of their start order can be delivered out of order.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from temporalio import activity, workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError

with workflow.unsafe.imports_passed_through():
    from collections.abc import Awaitable, Callable, Sequence
    from typing import Any
    from uuid import UUID

    from opentelemetry import metrics
    from opentelemetry.metrics import Counter, Histogram
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import AsyncConnection
    from temporalio.client import Client, WorkflowExecutionStatus
    from temporalio.exceptions import WorkflowAlreadyStartedError
    from temporalio.service import RPCError, RPCStatusCode

    from horizon.core.auditing import not_audited
    from horizon.core.grants import TenantGrants
    from horizon.core.outbox import TOPIC, Consumer, Event
    from horizon.core.schedules import put_due
    from horizon.core.tenancy import TenantContext, current_tenant
    from horizon.core.unit_of_work import UnitOfWork
    from horizon.core.workflows.conventions import (
        DEFAULT_TASK_QUEUE,
        RETRY_POLICY,
        TenantScoped,
        start_tenant_workflow,
        workflow_id,
    )
    from horizon.core.workflows.interceptor import REJECTED
    from horizon.core.workflows.runs import StartedRuns

logger = logging.getLogger("horizon.outbox")

KIND = "outbox-dispatch"  # of the due work (the trigger writes it) and of the workflow id
ITEM = "events"  # the one item of the kind per tenant, and the workflow id's fixed key
TASK_QUEUE = DEFAULT_TASK_QUEUE
BUDGET = timedelta(minutes=30)  # the workflow's execution timeout, and its grant's TTL
LOOK = timedelta(minutes=1)  # while events are pending, the starter looks again after this
BATCH = 100  # pending events read at a time
MAX_BATCHES = 20  # per run; the starter's next look starts the rest
RUN_LIMIT = timedelta(minutes=18)  # a run starts no delivery after this, so it ends within BUDGET
MAX_FAILED_RUNS = 12  # runs whose delivery of one event failed, a run a few minutes, before the event is parked
RETENTION = timedelta(days=7)  # delivered events, and consumers' records, are kept this long
PURGE_BATCH = 1_000  # rows per delete statement
MAX_PURGE_STATEMENTS = 50  # per run and table
ACTIVITY_TIMEOUT = timedelta(minutes=2)
# A consumer that fails waits 1 s, 2 s, 4 s …, eight attempts in all, and one delivery takes at most
# `DELIVERY_WINDOW`, hung attempts included; then the run stops, or the event is parked (see the module notes).
DELIVERY_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=1),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=5),
    maximum_attempts=8,
)
DELIVERY_WINDOW = timedelta(minutes=6)  # one delivery, its retries included: RUN_LIMIT + this stays within BUDGET
_FAILURE = re.compile(r"[A-Za-z_][A-Za-z0-9_.]{0,127}")

_instruments: dict[str, Counter | Histogram] = {}  # made on first use: the sandbox runs this body for each run


def _counter(name: str, description: str) -> Counter:
    if name not in _instruments:
        _instruments[name] = metrics.get_meter("horizon.outbox").create_counter(name, description=description)
    made = _instruments[name]
    assert isinstance(made, Counter)
    return made


def _lag() -> Histogram:
    name = "horizon.outbox.dispatch_lag"
    if name not in _instruments:
        _instruments[name] = metrics.get_meter("horizon.outbox").create_histogram(
            name, unit="s", description="Age of a tenant's oldest pending event when the scheduler looks"
        )
    made = _instruments[name]
    assert isinstance(made, Histogram)
    return made


_PENDING = text(
    "SELECT event_id FROM core.outbox "
    "WHERE tenant_id = :tenant_id AND dispatched_at IS NULL AND parked_at IS NULL "
    "ORDER BY created_at, event_id LIMIT :batch"
)
_EVENT = text(
    "SELECT event_id, topic, payload, created_at FROM core.outbox "
    "WHERE tenant_id = :tenant_id AND event_id = :event_id AND dispatched_at IS NULL AND parked_at IS NULL"
)
_DELIVERED = text(
    "UPDATE core.outbox SET dispatched_at = now() "
    "WHERE tenant_id = :tenant_id AND event_id = :event_id AND dispatched_at IS NULL AND parked_at IS NULL"
)
_FAILED = text(
    "UPDATE core.outbox SET attempts = attempts + 1 "
    "WHERE tenant_id = :tenant_id AND event_id = :event_id AND dispatched_at IS NULL AND parked_at IS NULL "
    "RETURNING attempts"
)
_PARK = text(
    "UPDATE core.outbox SET parked_at = now(), failure = :failure "
    "WHERE tenant_id = :tenant_id AND event_id = :event_id AND dispatched_at IS NULL AND parked_at IS NULL"
)
_REDRIVE = text("SELECT topic, redriven FROM core.redrive_outbox(CAST(:topic AS text))")
_PARKED = text("SELECT count(*) FROM core.outbox WHERE tenant_id = :tenant_id AND parked_at IS NOT NULL")
_PURGE_EVENTS = text(
    "DELETE FROM core.outbox WHERE tenant_id = :tenant_id AND event_id IN ("
    "SELECT event_id FROM core.outbox WHERE tenant_id = :tenant_id "
    "AND dispatched_at < now() - make_interval(secs => :keep) ORDER BY dispatched_at LIMIT :batch)"
)
_PURGE_CONSUMED = text(
    "DELETE FROM core.consumed_events WHERE (tenant_id, consumer, event_id) IN ("
    "SELECT c.tenant_id, c.consumer, c.event_id FROM core.consumed_events c WHERE c.tenant_id = :tenant_id "
    "AND c.consumed_at < now() - make_interval(secs => :keep) "
    "AND NOT EXISTS (SELECT 1 FROM core.outbox o WHERE o.tenant_id = c.tenant_id AND o.event_id = c.event_id "
    "                AND o.dispatched_at IS NULL) "  # pending or parked: keep the record
    "ORDER BY c.consumed_at LIMIT :batch)"
)
_OLDEST = text(
    "SELECT (SELECT min(created_at) FROM core.outbox "
    "        WHERE tenant_id = :tenant_id AND dispatched_at IS NULL AND parked_at IS NULL), "
    "       (SELECT min(dispatched_at) FROM core.outbox WHERE tenant_id = :tenant_id AND dispatched_at IS NOT NULL)"
)


@dataclass(frozen=True, kw_only=True)
class DispatchInput(TenantScoped):
    pass


@dataclass(frozen=True, kw_only=True)
class EventInput(TenantScoped):
    event_id: str


@dataclass(frozen=True, kw_only=True)
class ParkInput(TenantScoped):
    event_id: str
    failure: str


@dataclass(frozen=True)
class Dispatched:
    delivered: int
    parked: int
    purged: int


def _tenant() -> TenantContext:
    context = current_tenant()  # bound by the interceptor from the verified grant
    if context is None:
        raise ApplicationError("no tenant context: activities run behind TenantGrantInterceptor", non_retryable=True)
    return context


async def pending_events(unit_of_work: UnitOfWork, context: TenantContext, *, batch: int = BATCH) -> list[UUID]:
    """The ids of the tenant's oldest pending events, at most `batch`."""
    async with unit_of_work.transaction(context) as connection:
        found = await connection.execute(_PENDING, {"tenant_id": context.tenant_id, "batch": batch})
        return [row[0] for row in found]


async def deliver_event(
    unit_of_work: UnitOfWork, context: TenantContext, event_id: UUID, consumers: Sequence[Consumer]
) -> bool:
    """Run every consumer of the event's topic, then mark it delivered. `False` when it is not pending any more
    (delivered or parked meanwhile). A consumer that raises leaves it pending."""
    async with unit_of_work.transaction(context) as connection:
        row = (await connection.execute(_EVENT, {"tenant_id": context.tenant_id, "event_id": event_id})).first()
    if row is None:
        return False
    event = Event(row[0], row[1], row[2], row[3])
    for consumer in consumers:
        if consumer.topic == event.topic:
            await consumer.handle(context, event)
    async with unit_of_work.transaction(context) as connection:
        marked = await connection.execute(_DELIVERED, {"tenant_id": context.tenant_id, "event_id": event_id})
    if marked.rowcount == 0:
        return False
    _counter("horizon.outbox.events_delivered", "Outbox events delivered").add(1)
    return True


async def count_failure(unit_of_work: UnitOfWork, context: TenantContext, event_id: UUID, failure: str) -> bool:
    """Count a run whose delivery of the event failed; park the event once `limit` runs have. `True` when parked."""
    async with unit_of_work.transaction(context) as connection:
        counted = (await connection.execute(_FAILED, {"tenant_id": context.tenant_id, "event_id": event_id})).scalar()
    if counted is None or counted < MAX_FAILED_RUNS:
        return False
    return await park_event(unit_of_work, context, event_id, failure)


async def park_event(unit_of_work: UnitOfWork, context: TenantContext, event_id: UUID, failure: str) -> bool:
    """Keep the event and deliver it no more; `failure` names the exception class, never its message."""
    name = failure if _FAILURE.fullmatch(failure) else "Error"
    async with unit_of_work.transaction(context) as connection:
        parked = await connection.execute(
            _PARK, {"tenant_id": context.tenant_id, "event_id": event_id, "failure": name}
        )
    if parked.rowcount == 0:
        return False
    _counter("horizon.outbox.events_parked", "Outbox events parked after their delivery kept failing").add(1)
    logger.warning("outbox event parked", extra={"event_id": str(event_id), "failure": name})
    return True


async def redrive_parked(
    connection: AsyncConnection, context: TenantContext, topic: str | None = None
) -> dict[str, int]:
    """Make the tenant's parked events (of `topic`, if given) pending again and its dispatcher due, in the caller's
    transaction, which audits it. Returns how many of each topic. Runs as the API's role."""
    if topic is not None and not TOPIC.fullmatch(topic):
        raise ValueError("a topic is named like 'forecasting.run_completed'")
    redriven = {row[0]: row[1] for row in await connection.execute(_REDRIVE, {"topic": topic})}
    if redriven:
        await put_due(connection, context.tenant_id, KIND, ITEM, datetime.now(UTC))
    return redriven


async def parked_count(unit_of_work: UnitOfWork, context: TenantContext) -> int:
    """How many events of the tenant are parked."""
    async with unit_of_work.transaction(context) as connection:
        return int((await connection.execute(_PARKED, {"tenant_id": context.tenant_id})).scalar_one())


async def purge_delivered(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    *,
    keep: timedelta = RETENTION,
    batch: int = PURGE_BATCH,
    max_statements: int = MAX_PURGE_STATEMENTS,
    beat: Callable[[], None] = lambda: None,
) -> int:
    """Delete delivered events and consumers' records older than `keep`, `batch` rows per statement. Returns
    how many events it deleted."""
    purged = 0
    for statement in (_PURGE_EVENTS, _PURGE_CONSUMED):
        for _ in range(max_statements):
            async with unit_of_work.transaction(context) as connection:
                deleted = await connection.execute(
                    statement, {"tenant_id": context.tenant_id, "keep": keep.total_seconds(), "batch": batch}
                )
            count = deleted.rowcount or 0
            if statement is _PURGE_EVENTS:
                purged += count
            beat()
            if count < batch:
                break
    _counter("horizon.outbox.events_purged", "Delivered outbox events removed").add(purged)
    return purged


def dispatch_activities(unit_of_work: UnitOfWork, consumers: Sequence[Consumer]) -> Sequence[Callable[..., Any]]:
    """The dispatcher's activities, around the worker's database (`worker_rt`) and the modules' consumers."""

    @activity.defn(name="outbox.pending")
    @not_audited("reads which events are pending")
    async def pending(arg: DispatchInput) -> list[str]:
        return [str(event_id) for event_id in await pending_events(unit_of_work, _tenant())]

    @activity.defn(name="outbox.deliver")
    @not_audited("delivers an event; each consumer records its own effects")
    async def deliver(arg: EventInput) -> bool:
        return await deliver_event(unit_of_work, _tenant(), UUID(arg.event_id), consumers)

    @activity.defn(name="outbox.park")
    @not_audited("marks an event that kept failing; it is counted and logged")
    async def park(arg: ParkInput) -> bool:
        return await park_event(unit_of_work, _tenant(), UUID(arg.event_id), arg.failure)

    @activity.defn(name="outbox.failed")
    @not_audited("counts a failed delivery on its event")
    async def failed(arg: ParkInput) -> bool:
        return await count_failure(unit_of_work, _tenant(), UUID(arg.event_id), arg.failure)

    @activity.defn(name="outbox.purge")
    @not_audited("removes delivered events after their retention")
    async def purge(arg: DispatchInput) -> int:
        return await purge_delivered(unit_of_work, _tenant(), beat=activity.heartbeat)

    return [pending, deliver, park, failed, purge]


def failure_of(error: ActivityError) -> str:
    """The exception class that made the delivery fail, from Temporal's error chain."""
    cause = error.cause
    if isinstance(cause, ApplicationError) and cause.type:
        return cause.type
    return type(cause).__name__ if cause is not None else type(error).__name__


def refused(error: ActivityError) -> bool:
    """A consumer refused the event (a non-retryable error of its own): no later run would deliver it."""
    cause = error.cause
    return isinstance(cause, ApplicationError) and cause.non_retryable and cause.type != REJECTED


def rejected(error: ActivityError) -> bool:
    """The worker refused the grant: the run's fault, not the event's."""
    cause = error.cause
    return isinstance(cause, ApplicationError) and cause.type == REJECTED


@workflow.defn(name="outbox-dispatch")
class OutboxDispatchWorkflow:
    @workflow.run
    async def run(self, arg: DispatchInput) -> Dispatched:
        delivered = parked = 0
        deadline = workflow.now() + RUN_LIMIT
        stopped = False
        for _ in range(MAX_BATCHES):
            ids: list[str] = await workflow.execute_activity(
                "outbox.pending",
                arg,
                result_type=list[str],
                start_to_close_timeout=ACTIVITY_TIMEOUT,
                retry_policy=RETRY_POLICY,
            )
            for event_id in ids:  # in order: one at a time
                if workflow.now() >= deadline:
                    stopped = True
                    break
                try:
                    done: bool = await workflow.execute_activity(
                        "outbox.deliver",
                        EventInput(grant=arg.grant, event_id=event_id),
                        result_type=bool,
                        start_to_close_timeout=ACTIVITY_TIMEOUT,
                        schedule_to_close_timeout=DELIVERY_WINDOW,
                        retry_policy=DELIVERY_RETRY,
                    )
                    delivered += int(done)
                    continue
                except ActivityError as error:  # retries ran out
                    if rejected(error):
                        raise
                    failure = ParkInput(grant=arg.grant, event_id=event_id, failure=failure_of(error))
                    if refused(error):  # park it and go on with the next one
                        done = await workflow.execute_activity(
                            "outbox.park",
                            failure,
                            result_type=bool,
                            start_to_close_timeout=ACTIVITY_TIMEOUT,
                            retry_policy=RETRY_POLICY,
                        )
                        parked += int(done)
                        continue
                    done = await workflow.execute_activity(  # an outage, maybe: count it, and park it at the limit
                        "outbox.failed",
                        failure,
                        result_type=bool,
                        start_to_close_timeout=ACTIVITY_TIMEOUT,
                        retry_policy=RETRY_POLICY,
                    )
                    if done:
                        parked += 1
                        continue
                    stopped = True  # the event stays in its place; the next look starts a new run
                    break
            if stopped or len(ids) < BATCH:
                break
        purged: int = await workflow.execute_activity(
            "outbox.purge",
            arg,
            result_type=int,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
            heartbeat_timeout=timedelta(minutes=1),
            retry_policy=RETRY_POLICY,
        )
        return Dispatched(delivered, parked, purged)


type Starter = Callable[[TenantContext, str, datetime, datetime], Awaitable[datetime | None]]


def dispatch_starter(unit_of_work: UnitOfWork, client: Client, grants: TenantGrants) -> Starter:
    """The scheduler's starter of the kind (`horizon.core.schedules.Starter`); `unit_of_work` is the API's."""
    runs = StartedRuns.in_postgres(unit_of_work)

    async def start(context: TenantContext, item_id: str, due_at: datetime, now: datetime) -> datetime | None:
        del due_at
        if item_id != ITEM:
            return None  # not a row the trigger writes: drop it
        async with unit_of_work.transaction(context) as connection:
            row = (await connection.execute(_OLDEST, {"tenant_id": context.tenant_id})).one()
        oldest_pending: datetime | None = row[0]
        oldest_delivered: datetime | None = row[1]
        if oldest_pending is not None:
            _lag().record(max(0.0, (now - oldest_pending).total_seconds()))
            await _start(client, grants, runs, context)
            return now + LOOK
        if oldest_delivered is not None:
            purge_at = oldest_delivered + RETENTION
            if purge_at > now:
                return purge_at
            await _start(client, grants, runs, context)
            return now + LOOK
        return None

    return start


async def _start(client: Client, grants: TenantGrants, runs: StartedRuns, context: TenantContext) -> None:
    if await _running(client, context):
        return  # no grant for a start Temporal would refuse: a look a minute would cost a key-service call each
    try:
        await start_tenant_workflow(
            client,
            grants,
            runs,
            context,
            OutboxDispatchWorkflow.run,
            lambda grant: DispatchInput(grant=grant),
            kind=KIND,
            key=ITEM,
            task_queue=TASK_QUEUE,
            ttl=BUDGET,
            execution_timeout=BUDGET,  # a run that runs longer stops before its grant does; the next look goes on
            reuse_id=True,
        )
    except WorkflowAlreadyStartedError:
        pass  # the tenant's dispatcher is running: the next look starts it again if events are left


async def _running(client: Client, context: TenantContext) -> bool:
    handle = client.get_workflow_handle(workflow_id(str(context.tenant_id), KIND, ITEM))
    try:
        described = await handle.describe()
    except RPCError as error:
        if error.status == RPCStatusCode.NOT_FOUND:
            return False  # never ran
        raise
    return described.status == WorkflowExecutionStatus.RUNNING
