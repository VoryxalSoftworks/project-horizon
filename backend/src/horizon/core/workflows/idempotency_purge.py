"""The daily purge of expired idempotency keys (09-api-design §3.4, ADR-0020).

`platform.idempotency_keys` holds a key per keyed POST. Expired keys (older than 24 h) are ignored and taken
over already; this purge removes them, so the table stays about one day of keyed POSTs.

- **When.** A tenant's first key also writes its row in `core.due_work` (kind `idempotency-purge`), in the same
  transaction (`horizon.core.http.idempotency`). The scheduler takes the row once a day.
- **Start.** The scheduler's starter reads the tenant's keys in its context. With no expired key it starts
  nothing; otherwise it starts `IdempotencyPurgeWorkflow` with a grant for that workflow id alone, with the
  workflow's budget as its TTL. Either way the row is due again a day later, the first such time after now.
- **Deletes.** The activity runs on a worker as `worker_rt` (`NOBYPASSRLS`) in the grant's tenant context. It
  deletes in batches of `BATCH`, each its own short transaction, oldest first through the
  `(tenant_id, created_at)` index. A row that a request is taking over is locked: the `DELETE` waits for that
  request (at most `LOCK_WAIT`) and checks the age again on the row it committed, so a key taken over stays.
  No `FOR UPDATE`: it needs the `UPDATE` privilege, and the worker may only read and delete keys. A batch that
  waits longer ends the activity; the rest waits for the next day. An activity stops after `MAX_BATCHES`;
  the workflow runs at most `MAX_ACTIVITIES` and stops after `BUDGET`, before its grant expires. What is left
  waits for the next day. Two days' purges of one tenant never overlap: each ends within `BUDGET`.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from temporalio import activity, workflow
from temporalio.exceptions import ApplicationError

with workflow.unsafe.imports_passed_through():
    from collections.abc import Awaitable, Callable, Sequence
    from typing import Any

    from opentelemetry import metrics, trace
    from opentelemetry.metrics import Counter
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError
    from temporalio.client import Client
    from temporalio.exceptions import WorkflowAlreadyStartedError

    from horizon.core.auditing import not_audited
    from horizon.core.grants import TenantGrants
    from horizon.core.http.idempotency import PURGE_ITEM, PURGE_KIND, TTL
    from horizon.core.tenancy import TenantContext, current_tenant
    from horizon.core.unit_of_work import UnitOfWork
    from horizon.core.workflows.conventions import DEFAULT_TASK_QUEUE, RETRY_POLICY, TenantScoped, start_tenant_workflow
    from horizon.core.workflows.runs import StartedRuns

logger = logging.getLogger("horizon.idempotency_purge")

KIND = PURGE_KIND  # of the due work and of the workflow id
ITEM = PURGE_ITEM  # the one item of the kind per tenant
EVERY = timedelta(days=1)
BUDGET = timedelta(minutes=30)  # the workflow's execution timeout, and its grant's TTL
BATCH = 1_000  # keys per transaction
MAX_BATCHES = 200  # per activity: at most 200,000 keys, then the activity returns
MAX_ACTIVITIES = 10  # per workflow: at most 2 million keys a day per tenant
ACTIVITY_TIMEOUT = timedelta(minutes=10)
HEARTBEAT_TIMEOUT = timedelta(minutes=1)
LOCK_WAIT = timedelta(seconds=5)  # on a key a request holds; its own wait for a key is 2 s
TASK_QUEUE = DEFAULT_TASK_QUEUE

_tracer = trace.get_tracer(__name__)
_counters: dict[str, Counter] = {}  # made on first use: the workflow sandbox runs this module's body for each run


def _purged() -> Counter:
    if "purged" not in _counters:
        _counters["purged"] = metrics.get_meter("horizon.idempotency").create_counter(
            "horizon.idempotency.purged_keys", description="Expired idempotency keys removed"
        )
    return _counters["purged"]


_EXPIRED = text(
    "SELECT EXISTS (SELECT 1 FROM platform.idempotency_keys "
    "WHERE tenant_id = :tenant_id AND created_at < now() - make_interval(secs => :ttl))"
)
# The tenant's oldest expired keys. RLS binds the tenant too. The outer age check is evaluated again on a row
# that a request changed while the DELETE waited for it.
_LOCK_TIMEOUT = text("SELECT set_config('lock_timeout', :wait, true)")
_LOCK_NOT_AVAILABLE = "55P03"
_DELETE = text(
    """
    DELETE FROM platform.idempotency_keys
    WHERE tenant_id = :tenant_id
      AND key IN (
          SELECT key FROM platform.idempotency_keys
          WHERE tenant_id = :tenant_id AND created_at < now() - make_interval(secs => :ttl)
          ORDER BY created_at
          LIMIT :batch
      )
      AND created_at < now() - make_interval(secs => :ttl)
    """
)


def next_due(due_at: datetime, now: datetime) -> datetime:
    """The first daily due time after `now`: missed days run once, not once each."""
    missed = max(0, (now - due_at) // EVERY)
    return due_at + EVERY * (missed + 1)


@dataclass(frozen=True, kw_only=True)
class PurgeInput(TenantScoped):
    pass


@dataclass(frozen=True)
class Purged:
    removed: int
    batches: int
    more: bool  # the activity stopped at MAX_BATCHES: more may be expired


async def purge_expired(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    *,
    batch: int = BATCH,
    max_batches: int = MAX_BATCHES,
    beat: Callable[[], None] = lambda: None,
) -> Purged:
    """Delete `context`'s expired keys, `batch` per transaction, at most `max_batches` transactions. Records a
    span and a counter with the counts and the time only."""
    started = time.perf_counter()
    removed = batches = 0
    more = False
    with _tracer.start_as_current_span("idempotency.purge") as span:
        while True:
            if batches == max_batches:
                more = True
                break
            try:
                async with unit_of_work.transaction(context) as connection:
                    await connection.execute(_LOCK_TIMEOUT, {"wait": f"{int(LOCK_WAIT.total_seconds() * 1000)}ms"})
                    deleted = await connection.execute(
                        _DELETE, {"tenant_id": context.tenant_id, "ttl": TTL.total_seconds(), "batch": batch}
                    )
            except DBAPIError as exc:
                if getattr(exc.orig, "sqlstate", None) != _LOCK_NOT_AVAILABLE:
                    raise
                logger.warning("idempotency purge stopped: a key stayed locked", extra={"batches": batches})
                break
            batches += 1
            count = deleted.rowcount or 0
            removed += count
            beat()
            if count == 0:  # not `< batch`: a row taken over meanwhile is skipped, and more may be left
                break
        seconds = round(time.perf_counter() - started, 3)
        span.set_attributes(
            {"idempotency.removed": removed, "idempotency.batches": batches, "idempotency.seconds": seconds}
        )
    _purged().add(removed)
    logger.info("idempotency keys purged", extra={"removed": removed, "batches": batches, "seconds": seconds})
    return Purged(removed, batches, more)


def purge_activities(unit_of_work: UnitOfWork) -> Sequence[Callable[..., Any]]:
    """The purge's activity, around the worker's database (`worker_rt`)."""

    @activity.defn(name="idempotency.purge")
    @not_audited("removes expired request keys, which record no business change")
    async def purge(arg: PurgeInput) -> Purged:
        context = current_tenant()  # bound by the interceptor from the verified grant
        if context is None:
            raise ApplicationError(
                "no tenant context: activities run behind TenantGrantInterceptor", non_retryable=True
            )
        return await purge_expired(unit_of_work, context, beat=activity.heartbeat)

    return [purge]


@workflow.defn(name="idempotency-purge")
class IdempotencyPurgeWorkflow:
    @workflow.run
    async def run(self, arg: PurgeInput) -> int:
        removed = 0
        for _ in range(MAX_ACTIVITIES):
            purged: Purged = await workflow.execute_activity(
                "idempotency.purge",
                arg,
                result_type=Purged,
                start_to_close_timeout=ACTIVITY_TIMEOUT,
                heartbeat_timeout=HEARTBEAT_TIMEOUT,
                retry_policy=RETRY_POLICY,
            )
            removed += purged.removed
            if not purged.more:
                break
        return removed


type Starter = Callable[[TenantContext, str, datetime, datetime], Awaitable[datetime | None]]


def purge_starter(unit_of_work: UnitOfWork, client: Client, grants: TenantGrants) -> Starter:
    """The scheduler's starter of the kind (`horizon.core.schedules.Starter`); `unit_of_work` is the API's."""
    runs = StartedRuns.in_postgres(unit_of_work)

    async def start(context: TenantContext, item_id: str, due_at: datetime, now: datetime) -> datetime | None:
        if item_id != ITEM:
            return None  # not a row this kind writes: drop it
        async with unit_of_work.transaction(context) as connection:
            found = await connection.execute(_EXPIRED, {"tenant_id": context.tenant_id, "ttl": TTL.total_seconds()})
            expired = bool(found.scalar())
        if expired:
            try:
                await start_tenant_workflow(
                    client,
                    grants,
                    runs,
                    context,
                    IdempotencyPurgeWorkflow.run,
                    lambda grant: PurgeInput(grant=grant),
                    kind=KIND,
                    key=workflow_key(due_at),
                    task_queue=TASK_QUEUE,
                    ttl=BUDGET,
                    execution_timeout=BUDGET,  # a purge that waits or runs longer stops before its grant does
                )
            except WorkflowAlreadyStartedError:
                pass  # a start repeated after a crash: it ran already
        return next_due(due_at, now)

    return start


def workflow_key(due_at: datetime) -> str:
    return due_at.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
