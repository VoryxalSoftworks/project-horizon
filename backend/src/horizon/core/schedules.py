"""Scheduled tenant starts (ADR-0020): when a schedule is due, what is due across tenants, and the scheduler's tick.

- `Recurrence` (`horizon.core.recurrence`): daily or weekly, at a local time in an IANA time zone.
- `core.due_work` lists what is due: ids and times only, read across tenants (no RLS). A module writes its row with
  `put_due` / `drop_due` on the connection of the change that makes it due (a schedule saved by the API, say).
- `run_due` is one tick of the scheduler. It leases the oldest due rows (`FOR UPDATE` under a lease, so several
  replicas share the work), at most `per_tenant` per tenant per tick, so one tenant never holds back the others.
  For each row it makes the row's tenant context and calls the starter registered for the row's kind.

This is the fourth place that makes a `TenantContext` (08 §4.1). A row names a tenant and an item, nothing else.
The starter reads the item in that tenant's context, under RLS: a row that names an item its tenant does not have
starts nothing. The starter then starts the workflow through `start_tenant_workflow`, which issues a grant for
that one workflow id.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from horizon.core.tenancy import TenantContext

logger = logging.getLogger("horizon.schedules")

LEASE = timedelta(minutes=10)  # a row a scheduler took and did not finish is taken again after this


@dataclass(frozen=True, slots=True)
class DueWork:
    """A row of `core.due_work`: the tenant, what kind of work, which item, and when it fell due."""

    tenant_id: UUID
    kind: str
    item_id: str
    due_at: datetime


async def put_due(connection: AsyncConnection, tenant_id: UUID, kind: str, item_id: str, due_at: datetime) -> None:
    """Make the item due at `due_at`, replacing any due time it had (and any lease on it)."""
    await connection.execute(
        text(
            "INSERT INTO core.due_work (tenant_id, kind, item_id, due_at) VALUES (:tenant, :kind, :item, :due) "
            "ON CONFLICT (tenant_id, kind, item_id) DO UPDATE SET due_at = EXCLUDED.due_at, leased_until = NULL"
        ),
        {"tenant": tenant_id, "kind": kind, "item": item_id, "due": due_at},
    )


async def drop_due(connection: AsyncConnection, tenant_id: UUID, kind: str, item_id: str) -> None:
    """The item is not due any more (a paused or deleted schedule)."""
    await connection.execute(
        text("DELETE FROM core.due_work WHERE tenant_id = :tenant AND kind = :kind AND item_id = :item"),
        {"tenant": tenant_id, "kind": kind, "item": item_id},
    )


async def oldest_due(engine: AsyncEngine, now: datetime) -> datetime | None:
    """The due time of the oldest row that is due: how far behind the scheduler is."""
    async with engine.connect() as connection:
        found = await connection.execute(
            text("SELECT min(due_at) FROM core.due_work WHERE due_at <= :now"), {"now": now}
        )
        oldest: datetime | None = found.scalar()
    return oldest


async def _lease(engine: AsyncEngine, now: datetime, limit: int, per_tenant: int) -> list[DueWork]:
    async with engine.begin() as connection:
        found = await connection.execute(
            text(
                """
                UPDATE core.due_work d SET leased_until = :until
                FROM (
                    SELECT tenant_id, kind, item_id FROM (
                        SELECT tenant_id, kind, item_id, due_at,
                               row_number() OVER (PARTITION BY tenant_id ORDER BY due_at) AS position
                        FROM core.due_work
                        WHERE due_at <= :now AND (leased_until IS NULL OR leased_until <= :now)
                    ) ranked
                    WHERE position <= :per_tenant
                    ORDER BY due_at
                    LIMIT :limit
                ) picked
                WHERE (d.tenant_id, d.kind, d.item_id) = (picked.tenant_id, picked.kind, picked.item_id)
                  AND (d.leased_until IS NULL OR d.leased_until <= :now)
                RETURNING d.tenant_id, d.kind, d.item_id, d.due_at
                """
            ),
            {"now": now, "until": now + LEASE, "limit": limit, "per_tenant": per_tenant},
        )
        rows = found.mappings().all()
    return sorted(
        (DueWork(row["tenant_id"], row["kind"], row["item_id"], row["due_at"]) for row in rows),
        key=lambda work: work.due_at,
    )


async def _finish(engine: AsyncEngine, work: DueWork, next_due: datetime | None) -> None:
    """Move the row on to `next_due`, or drop it. A row the API changed meanwhile (its due time is not the one
    leased) is left as the API wrote it."""
    async with engine.begin() as connection:
        key = {"tenant": work.tenant_id, "kind": work.kind, "item": work.item_id, "due": work.due_at}
        if next_due is None:
            sql = (
                "DELETE FROM core.due_work "
                "WHERE tenant_id = :tenant AND kind = :kind AND item_id = :item AND due_at = :due"
            )
            await connection.execute(text(sql), key)
            return
        await connection.execute(
            text(
                "UPDATE core.due_work SET due_at = :next, leased_until = NULL "
                "WHERE tenant_id = :tenant AND kind = :kind AND item_id = :item AND due_at = :due"
            ),
            key | {"next": next_due},
        )


# A kind's starter: start what `item_id` names for the tenant, as it was due at `due_at`; return when it is due
# next, or None when it is not due any more. It reads the item in the tenant's context, so another tenant's item is
# not found: it returns None and starts nothing.
type Starter = Callable[[TenantContext, str, datetime, datetime], Awaitable[datetime | None]]


@dataclass(frozen=True, slots=True)
class Tick:
    started: int  # rows whose starter ran
    failed: int  # rows whose starter raised: taken again after the lease


async def run_due(
    engine: AsyncEngine,
    starters: Mapping[str, Starter],
    *,
    now: datetime,
    limit: int = 100,
    per_tenant: int = 5,
) -> Tick:
    """One tick: lease what is due and run each row's starter. A starter that raises leaves its row leased, so it
    is tried again after `LEASE`, and the tick goes on with the others."""
    started = failed = 0
    for work in await _lease(engine, now, limit, per_tenant):
        starter = starters.get(work.kind)
        if starter is None:  # a kind this scheduler does not start: another one may; left leased
            continue
        try:
            next_due = await starter(TenantContext(work.tenant_id), work.item_id, work.due_at, now)
        except Exception:  # one tenant's failure never stops the tick
            failed += 1
            logger.exception("scheduled start failed", extra={"kind": work.kind, "tenant_id": str(work.tenant_id)})
            continue
        await _finish(engine, work, next_due)
        started += 1
    return Tick(started, failed)
