"""The daily purge of the records of expired tenant grants (08 §4.1, ADR-0020).

`platform.grant_runs` holds a row per grant that started a run (runs.py). An expired grant drives nothing, so its
row is useless. The mechanism is that of the idempotency key purge (idempotency_purge.py):

- **When.** A tenant's first record also writes its row in `core.due_work` (kind `grant-runs-purge`): a trigger does
  it (migration `20261222_1600_grant_runs_purge`), since the worker has no rights there. The scheduler takes the row
  once a day.
- **Start.** The scheduler's starter starts `GrantRunsPurgeWorkflow` with a grant for that workflow id alone, with the
  workflow's budget as its TTL. It does not look for expired rows first: the record of the previous day's purge is
  always one.
- **Deletes.** The activity runs on a worker as `worker_rt` (`NOBYPASSRLS`) in the grant's tenant context. It deletes
  in batches of `BATCH`, each its own short transaction, oldest first through the `(tenant_id, expires_at)` index.
  An activity stops after `MAX_BATCHES`; the workflow runs at most `MAX_ACTIVITIES` and stops after `BUDGET`, before
  its grant expires. What is left waits for the next day.
- **Never early.** A row goes only `CLOCK_SKEW` after its grant expired. A worker checks a grant's expiry by its own
  clock: one behind the database's could accept a grant whose row is gone, and a copied grant could then own it. The
  table's `delete_expired` policy also refuses to delete the row of a live grant.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta

from temporalio import activity, workflow
from temporalio.exceptions import ApplicationError

with workflow.unsafe.imports_passed_through():
    from collections.abc import Awaitable, Callable, Sequence
    from typing import Any

    from opentelemetry import metrics, trace
    from opentelemetry.metrics import Counter
    from sqlalchemy import text
    from temporalio.client import Client
    from temporalio.exceptions import WorkflowAlreadyStartedError

    from horizon.core.auditing import not_audited
    from horizon.core.grants import CLOCK_SKEW, TenantGrants
    from horizon.core.tenancy import TenantContext, current_tenant
    from horizon.core.unit_of_work import UnitOfWork
    from horizon.core.workflows.conventions import DEFAULT_TASK_QUEUE, RETRY_POLICY, TenantScoped, start_tenant_workflow
    from horizon.core.workflows.idempotency_purge import Purged, next_due, workflow_key
    from horizon.core.workflows.runs import StartedRuns

logger = logging.getLogger("horizon.grant_runs_purge")

KIND = "grant-runs-purge"  # of the due work (the trigger writes it) and of the workflow id
ITEM = "grants"  # the one item of the kind per tenant
BUDGET = timedelta(minutes=30)  # the workflow's execution timeout, and its grant's TTL
BATCH = 1_000  # rows per transaction
MAX_BATCHES = 200  # per activity: at most 200,000 rows, then the activity returns
MAX_ACTIVITIES = 10  # per workflow: at most 2 million rows a day per tenant
ACTIVITY_TIMEOUT = timedelta(minutes=10)
HEARTBEAT_TIMEOUT = timedelta(minutes=1)
TASK_QUEUE = DEFAULT_TASK_QUEUE

_tracer = trace.get_tracer(__name__)
_counters: dict[str, Counter] = {}  # made on first use: the workflow sandbox runs this module's body for each run


def _purged() -> Counter:
    if "purged" not in _counters:
        _counters["purged"] = metrics.get_meter("horizon.grants").create_counter(
            "horizon.grants.purged_runs", description="Records of expired tenant grants removed"
        )
    return _counters["purged"]


# The tenant's oldest expired rows. RLS binds the tenant too. A row never changes, so no second check is needed.
_DELETE = text(
    """
    DELETE FROM platform.grant_runs
    WHERE tenant_id = :tenant_id
      AND grant_digest IN (
          SELECT grant_digest FROM platform.grant_runs
          WHERE tenant_id = :tenant_id AND expires_at < now() - make_interval(secs => :skew)
          ORDER BY expires_at
          LIMIT :batch
      )
    """
)


@dataclass(frozen=True, kw_only=True)
class GrantRunsPurgeInput(TenantScoped):
    pass


async def purge_expired(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    *,
    batch: int = BATCH,
    max_batches: int = MAX_BATCHES,
    beat: Callable[[], None] = lambda: None,
) -> Purged:
    """Delete `context`'s expired rows, `batch` per transaction, at most `max_batches` transactions. Records a span
    and a counter with the counts and the time only."""
    started = time.perf_counter()
    removed = batches = 0
    more = True
    params = {"tenant_id": context.tenant_id, "skew": CLOCK_SKEW.total_seconds(), "batch": batch}
    with _tracer.start_as_current_span("grant_runs.purge") as span:
        while more and batches < max_batches:
            async with unit_of_work.transaction(context) as connection:
                deleted = await connection.execute(_DELETE, params)
            batches += 1
            removed += deleted.rowcount
            more = deleted.rowcount == batch
            beat()
        seconds = round(time.perf_counter() - started, 3)
        span.set_attributes(
            {"grant_runs.removed": removed, "grant_runs.batches": batches, "grant_runs.seconds": seconds}
        )
    _purged().add(removed)
    logger.info("grant runs purged", extra={"removed": removed, "batches": batches, "seconds": seconds})
    return Purged(removed, batches, more)


def purge_activities(unit_of_work: UnitOfWork) -> Sequence[Callable[..., Any]]:
    """The purge's activity, around the worker's database (`worker_rt`)."""

    @activity.defn(name="grant_runs.purge")
    @not_audited("removes the records of expired grants, which record no business change")
    async def purge(arg: GrantRunsPurgeInput) -> Purged:
        context = current_tenant()  # bound by the interceptor from the verified grant
        if context is None:
            raise ApplicationError(
                "no tenant context: activities run behind TenantGrantInterceptor", non_retryable=True
            )
        return await purge_expired(unit_of_work, context, beat=activity.heartbeat)

    return [purge]


@workflow.defn(name="grant-runs-purge")
class GrantRunsPurgeWorkflow:
    @workflow.run
    async def run(self, arg: GrantRunsPurgeInput) -> int:
        removed = 0
        for _ in range(MAX_ACTIVITIES):
            purged: Purged = await workflow.execute_activity(
                "grant_runs.purge",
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


def purge_starter(
    unit_of_work: UnitOfWork, client: Client, grants: TenantGrants
) -> Callable[[TenantContext, str, datetime, datetime], Awaitable[datetime | None]]:
    """The scheduler's starter of the kind (`horizon.core.schedules.Starter`); `unit_of_work` is the API's."""
    runs = StartedRuns.in_postgres(unit_of_work)

    async def start(context: TenantContext, item_id: str, due_at: datetime, now: datetime) -> datetime | None:
        if item_id != ITEM:
            return None  # not a row this kind writes: drop it
        try:
            await start_tenant_workflow(
                client,
                grants,
                runs,
                context,
                GrantRunsPurgeWorkflow.run,
                lambda grant: GrantRunsPurgeInput(grant=grant),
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
