"""Scheduled tenant starts (ADR-0020): when a schedule is due, what is due across tenants, and the scheduler's tick.

- `Recurrence` (`horizon.core.recurrence`): daily or weekly, at a local time in an IANA time zone.
- `core.due_work` lists what is due: ids and times only, read across tenants (no RLS). A module writes its row with
  `put_due` / `drop_due` on the connection of the change that makes it due (a schedule saved by the API, say).
- `run_due` is one tick of the scheduler. It leases the oldest due rows of the kinds it starts (`FOR UPDATE SKIP
  LOCKED`, so replicas take disjoint rows), at most `per_tenant` per tenant per tick, so one tenant never holds
  back the others. For each row it makes the row's tenant context and calls the kind's starter, a few at a time.
  A start that fails is held back longer after each failure (`backoff`).
- Every due and lease comparison uses the database's clock (`now()`), never a replica's: a replica whose clock is
  wrong neither takes rows early nor shortens or stretches a lease. The starters get that time too. `now=` replaces
  it in tests only, which need a fixed day.
- A tenant that is not active (being closed, ADR-0026) starts nothing, but for the kinds of `while_closed`: each row
  keeps its due time and is looked at again after `HOLD`. Reopening the tenant ends the hold at once.

This is the fourth place that makes a `TenantContext` (08 §4.1). A row names a tenant and an item, nothing else.
The starter reads the item in that tenant's context, under RLS: a row that names an item its tenant does not have
starts nothing. The starter then starts the workflow through `start_tenant_workflow`, which issues a grant for
that one workflow id.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from horizon.core.tenancy import TenantContext
from horizon.core.tenant_status import is_active, tenant_is_active
from horizon.core.unit_of_work import UnitOfWork

logger = logging.getLogger("horizon.schedules")

LEASE = timedelta(minutes=10)  # a row a scheduler took and did not finish is taken again after this
MAX_BACKOFF = timedelta(days=1)  # the longest a row whose start keeps failing waits
HOLD = timedelta(hours=1)  # how long a row of a tenant that is not active waits before it is looked at again
START_TIMEOUT = timedelta(seconds=60)  # one start: the schedule, the snapshot, a grant and the Temporal call
# How long a tick begins starts. While Temporal or the key service hangs, each start takes its whole timeout: a tick of
# 200 rows would then outlast the lease of its last ones, and say nothing of the failures until its end.
BEGIN_WITHIN = timedelta(minutes=2)
STUCK_AFTER = 3  # failed starts in a row after which a row needs a person: over an hour of trying
STUCK_SCAN = 50  # tenants (and kinds) looked at for that count
SCAN_FACTOR = 5  # rows locked per row taken: room for the per-tenant cap to pass over a crowded tenant


@dataclass(frozen=True, slots=True)
class DueWork:
    """A row of `core.due_work`: the tenant, what kind of work, which item, and when it fell due."""

    tenant_id: UUID
    kind: str
    item_id: str
    due_at: datetime
    attempts: int = 0  # starts that failed in a row


async def put_due(connection: AsyncConnection, tenant_id: UUID, kind: str, item_id: str, due_at: datetime) -> None:
    """Make the item due at `due_at`, replacing any due time it had (and any lease on it)."""
    await connection.execute(
        text(
            "INSERT INTO core.due_work (tenant_id, kind, item_id, due_at) VALUES (:tenant, :kind, :item, :due) "
            "ON CONFLICT (tenant_id, kind, item_id) DO UPDATE SET due_at = EXCLUDED.due_at, leased_until = NULL"
        ),
        {"tenant": tenant_id, "kind": kind, "item": item_id, "due": due_at},
    )


async def enrol_due(connection: AsyncConnection, tenant_id: UUID, kind: str, item_id: str, due_at: datetime) -> None:
    """Make the item due at `due_at`, unless it has a row already: that one keeps its time, its lease and its failures.
    For the enrolment of a tenant, which may be repeated. It needs no right to change a row, so the provisioner, whose
    role reaches this table of all tenants, cannot postpone another tenant's work."""
    await connection.execute(
        text(
            "INSERT INTO core.due_work (tenant_id, kind, item_id, due_at) VALUES (:tenant, :kind, :item, :due) "
            "ON CONFLICT (tenant_id, kind, item_id) DO NOTHING"
        ),
        {"tenant": tenant_id, "kind": kind, "item": item_id, "due": due_at},
    )


async def drop_due(connection: AsyncConnection, tenant_id: UUID, kind: str, item_id: str) -> None:
    """The item is not due any more (a paused or deleted schedule)."""
    await connection.execute(
        text("DELETE FROM core.due_work WHERE tenant_id = :tenant AND kind = :kind AND item_id = :item"),
        {"tenant": tenant_id, "kind": kind, "item": item_id},
    )


async def due_lag(engine: AsyncEngine) -> timedelta:
    """How far behind the scheduler is: the age of the oldest row that is due, by the database's clock; zero when
    none is. A row on hold is not late, and neither is one that waits after a failed start: `stuck_work` counts those.
    Both are late from the moment they may be taken again."""
    async with engine.connect() as connection:
        found = await connection.execute(
            text(
                "SELECT coalesce(now() - min(since), interval '0') FROM ("
                "SELECT greatest(due_at, held_until, CASE WHEN attempts > 0 THEN leased_until END) AS since "
                "FROM core.due_work WHERE due_at <= now()) due WHERE since <= now()"
            )
        )
        lag: timedelta = found.scalar_one()
    return lag


async def stuck_work(engine: AsyncEngine, *, while_closed: Collection[str] = ()) -> dict[str, int]:
    """How many due rows of each kind failed `STUCK_AFTER` times in a row or more. Rows of a tenant that is not active
    do not count, unless their kind is one of `while_closed`: nobody waits for them. Looks at `STUCK_SCAN` pairs of
    tenant and kind at most, so many failures at once cost no more than that; the count is then a floor."""
    async with engine.connect() as connection:
        found = await connection.execute(
            text(
                "SELECT tenant_id, kind, count(*) AS rows FROM core.due_work "
                "WHERE due_at <= now() AND attempts >= :attempts AND (held_until IS NULL OR held_until <= now()) "
                "GROUP BY tenant_id, kind ORDER BY tenant_id, kind LIMIT :scan"
            ),
            {"attempts": STUCK_AFTER, "scan": STUCK_SCAN},
        )
        failing = found.all()
    unit_of_work = UnitOfWork(engine)
    active: dict[UUID, bool] = {}
    stuck: dict[str, int] = {}
    for tenant_id, kind, rows in failing:
        if kind not in while_closed:
            if tenant_id not in active:
                active[tenant_id] = await tenant_is_active(unit_of_work, TenantContext(tenant_id))
            if not active[tenant_id]:
                continue
        stuck[kind] = stuck.get(kind, 0) + rows
    return stuck


async def _lease(
    engine: AsyncEngine, now: datetime | None, kinds: Sequence[str], limit: int, per_tenant: int
) -> tuple[datetime | None, list[DueWork]]:
    """Lease up to `limit` due rows of `kinds`, at most `per_tenant` per tenant, oldest first.

    The oldest `limit * SCAN_FACTOR` candidates are locked with `SKIP LOCKED`, so a replica never waits for
    another and two replicas take disjoint rows. Only kinds this scheduler starts are taken: a kind it does not
    know is left for one that does. Also returns the time the rows were taken at, None when none was."""
    async with engine.begin() as connection:
        found = await connection.execute(
            text(
                """
                WITH clock AS (
                    SELECT coalesce(CAST(:now AS timestamptz), now()) AS at  -- the database's time; a test's own day
                ), candidates AS (
                    -- By when each could be taken: rows that wait again and again do not go before newer work.
                    SELECT tenant_id, kind, item_id, greatest(due_at, held_until) AS since FROM core.due_work, clock
                    WHERE due_at <= clock.at AND (leased_until IS NULL OR leased_until <= clock.at)
                      AND (held_until IS NULL OR held_until <= clock.at)
                      AND kind = ANY(:kinds)
                    ORDER BY since
                    LIMIT :scan
                    FOR UPDATE SKIP LOCKED
                ), picked AS (
                    SELECT tenant_id, kind, item_id FROM (
                        SELECT tenant_id, kind, item_id, since,
                               row_number() OVER (PARTITION BY tenant_id ORDER BY since) AS position
                        FROM candidates
                    ) ranked
                    WHERE position <= :per_tenant
                    ORDER BY since
                    LIMIT :limit
                )
                UPDATE core.due_work d SET leased_until = clock.at + :lease
                FROM picked, clock
                WHERE (d.tenant_id, d.kind, d.item_id) = (picked.tenant_id, picked.kind, picked.item_id)
                RETURNING d.tenant_id, d.kind, d.item_id, d.due_at, d.attempts, clock.at AS taken_at
                """
            ),
            {
                "now": now,
                "lease": LEASE,
                "kinds": list(kinds),
                "scan": limit * SCAN_FACTOR,
                "limit": limit,
                "per_tenant": per_tenant,
            },
        )
        rows = found.mappings().all()
    taken_at: datetime | None = rows[0]["taken_at"] if rows else None
    return taken_at, sorted(
        (DueWork(row["tenant_id"], row["kind"], row["item_id"], row["due_at"], row["attempts"]) for row in rows),
        key=lambda work: work.due_at,
    )


async def _finish(engine: AsyncEngine, work: DueWork, next_due: datetime | None) -> None:
    """Move the row on to `next_due`, or drop it. A row the API changed meanwhile (its due time is not the one
    leased) is left as the API wrote it."""
    key = {"tenant": work.tenant_id, "kind": work.kind, "item": work.item_id, "due": work.due_at}
    async with engine.begin() as connection:
        if next_due is None:
            sql = (
                "DELETE FROM core.due_work "
                "WHERE tenant_id = :tenant AND kind = :kind AND item_id = :item AND due_at = :due"
            )
            await connection.execute(text(sql), key)
            return
        await connection.execute(
            text(
                "UPDATE core.due_work SET due_at = :next, leased_until = NULL, attempts = 0 "
                "WHERE tenant_id = :tenant AND kind = :kind AND item_id = :item AND due_at = :due"
            ),
            key | {"next": next_due},
        )


def backoff(attempts: int) -> timedelta:
    """How long a row whose start failed `attempts` times in a row waits: 10 min, 20, 40 … at most a day."""
    held: timedelta = LEASE * (2 ** min(attempts, 10))
    return min(held, MAX_BACKOFF)


async def _failed(engine: AsyncEngine, work: DueWork, now: datetime | None) -> None:
    """Hold the row back for longer after each failure, so a start that keeps failing costs little."""
    async with engine.begin() as connection:
        await connection.execute(
            text(
                "UPDATE core.due_work SET attempts = attempts + 1, "
                "leased_until = coalesce(CAST(:now AS timestamptz), now()) + :hold "
                "WHERE tenant_id = :tenant AND kind = :kind AND item_id = :item AND due_at = :due"
            ),
            {
                "tenant": work.tenant_id,
                "kind": work.kind,
                "item": work.item_id,
                "due": work.due_at,
                "now": now,
                "hold": backoff(work.attempts),
            },
        )


# A kind's starter: start what `item_id` names for the tenant, as it was due at `due_at`; return when it is due
# next, or None when it is not due any more. It reads the item in the tenant's context, so another tenant's item is
# not found: it returns None and starts nothing.
type Starter = Callable[[TenantContext, str, datetime, datetime], Awaitable[datetime | None]]


class StartLater(Exception):  # noqa: N818 - not an error: the start waits
    """Raised by a starter that cannot start now, though nothing failed: the row keeps its due time and is looked at
    again after `wait`. It is on hold until then, so it counts neither as late nor as a failed start."""

    def __init__(self, wait: timedelta) -> None:
        super().__init__(f"to be started after {wait}")
        self.wait = wait


@dataclass(frozen=True, slots=True)
class Tick:
    started: int  # rows whose starter ran
    failed: int  # rows whose starter raised or timed out: held back (`backoff`), then taken again
    full: bool  # the tick took `limit` rows: more may be due, so the next one starts at once


async def run_due(
    engine: AsyncEngine,
    starters: Mapping[str, Starter],
    *,
    now: datetime | None = None,
    limit: int = 200,
    per_tenant: int = 5,
    at_once: int = 16,
    while_closed: Collection[str] = (),
    stop: asyncio.Event | None = None,
) -> Tick:
    """One tick: lease what is due and run each row's starter, `at_once` at a time. A starter that raises or runs
    longer than `START_TIMEOUT` is held back (`backoff`), and the tick goes on with the others. A row whose starter
    raises `StartLater`, or whose tenant is not active (unless its kind is one of `while_closed`), is put on hold
    and counts as neither started nor failed. Rows not begun once `stop` is set, or after `BEGIN_WITHIN`, are given
    back, so a tick ends in `BEGIN_WITHIN` and one start's time at most. Times are the database's; `now` replaces
    them in tests only."""
    taken_at, leased = await _lease(engine, now, list(starters), limit, per_tenant)
    if taken_at is None:  # nothing was due
        return Tick(0, 0, full=False)
    at = taken_at
    gate = asyncio.Semaphore(at_once)
    unit_of_work = UnitOfWork(engine)
    outcomes: list[bool] = []
    clock = asyncio.get_running_loop().time
    begin_until = clock() + BEGIN_WITHIN.total_seconds()

    async def one(work: DueWork) -> None:
        async with gate:
            if (stop is not None and stop.is_set()) or clock() >= begin_until:
                await _give_back(engine, work)
                return
            try:
                async with asyncio.timeout(START_TIMEOUT.total_seconds()):
                    context = TenantContext(work.tenant_id)
                    if work.kind not in while_closed and await _held(unit_of_work, context, work, at):
                        return
                    try:
                        next_due = await starters[work.kind](context, work.item_id, work.due_at, at)
                    except StartLater as later:
                        await _wait(engine, work, at + later.wait)
                        return
                await _finish(engine, work, next_due)
                outcomes.append(True)
            except Exception:  # one tenant's failure never stops the tick
                outcomes.append(False)
                logger.exception("scheduled start failed", extra={"kind": work.kind, "tenant_id": str(work.tenant_id)})
                try:
                    await _failed(engine, work, now)
                except Exception:  # the database is down too: the lease runs out and the row is taken again
                    logger.exception("scheduled start not held back")

    await asyncio.gather(*(one(work) for work in leased))
    return Tick(outcomes.count(True), outcomes.count(False), len(leased) >= limit)


async def _held(unit_of_work: UnitOfWork, context: TenantContext, work: DueWork, at: datetime) -> bool:
    """Whether the row waits because its tenant is not active; it is then on hold until `HOLD` after `at`.

    The tenant may be reopened meanwhile, which ends its holds. So the status is read again under the row's lock: the
    reopening either has committed and is seen here, or comes after the lock and clears the hold written here."""
    if await tenant_is_active(unit_of_work, context):
        return False
    key = {"tenant": work.tenant_id, "kind": work.kind, "item": work.item_id}
    row = "WHERE tenant_id = :tenant AND kind = :kind AND item_id = :item"
    async with unit_of_work.transaction(context) as connection:
        await connection.execute(text(f"SELECT due_at FROM core.due_work {row} FOR UPDATE"), key)  # noqa: S608
        if (await connection.execute(select(is_active(context.tenant_id)))).scalar_one():
            return False
        await connection.execute(
            text(f"UPDATE core.due_work SET leased_until = NULL, held_until = :until {row}"),  # noqa: S608
            key | {"until": at + HOLD},
        )
    return True


async def _wait(engine: AsyncEngine, work: DueWork, until: datetime) -> None:
    async with engine.begin() as connection:
        await connection.execute(
            text(
                "UPDATE core.due_work SET leased_until = NULL, held_until = :until, attempts = 0 "
                "WHERE tenant_id = :tenant AND kind = :kind AND item_id = :item AND due_at = :due"
            ),
            {
                "tenant": work.tenant_id,
                "kind": work.kind,
                "item": work.item_id,
                "due": work.due_at,
                "until": until,
            },
        )


async def _give_back(engine: AsyncEngine, work: DueWork) -> None:
    async with engine.begin() as connection:
        await connection.execute(
            text(
                "UPDATE core.due_work SET leased_until = NULL "
                "WHERE tenant_id = :tenant AND kind = :kind AND item_id = :item AND due_at = :due"
            ),
            {"tenant": work.tenant_id, "kind": work.kind, "item": work.item_id, "due": work.due_at},
        )
