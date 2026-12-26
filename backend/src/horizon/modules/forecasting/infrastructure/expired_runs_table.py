"""`forecasting.expired_runs` and the functions that fill it (migration c5a8e1f4d729): the runs retention deleted."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import Column, DateTime, MetaData, Table, Uuid, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.expired import SECOND_LOOK

expired_runs = Table(
    "expired_runs",
    MetaData(schema="forecasting"),
    Column("tenant_id", Uuid, primary_key=True),
    Column("run_id", Uuid, primary_key=True),
    Column("expired_at", DateTime(timezone=True), nullable=False),
    Column("closed_at", DateTime(timezone=True)),
)


@dataclass(frozen=True, slots=True)
class PastRun:
    """A run past its retention, and what holds it; None when the next pass deletes it."""

    run_id: UUID
    ended_at: datetime
    held_by: str | None


async def runs_past_retention(connection: AsyncConnection) -> list[PastRun]:
    query = text("SELECT run_id, ended_at, held_by FROM forecasting.runs_past_retention() ORDER BY ended_at, run_id")
    return [PastRun(row.run_id, row.ended_at, row.held_by) for row in await connection.execute(query)]


async def expire_runs(connection: AsyncConnection, max_runs: int, clock: datetime) -> tuple[int, int]:
    """Delete what is due, and return how many runs went and how many wait for the next pass."""
    query = text("SELECT expired, waiting FROM forecasting.expire_runs(:most, :clock)")
    row = (await connection.execute(query, {"most": max_runs, "clock": clock})).one()
    return int(row.expired), int(row.waiting)


async def open_runs(connection: AsyncConnection) -> list[UUID]:
    """The deleted runs whose files and rows elsewhere may not all be gone."""
    query = select(expired_runs.c.run_id).where(expired_runs.c.closed_at.is_(None))
    return list((await connection.execute(query.order_by(expired_runs.c.run_id))).scalars())


async def close_runs(connection: AsyncConnection, run_ids: Sequence[UUID]) -> int:
    """Close those deleted long enough ago, by the database's clock, and return how many."""
    done = await connection.execute(
        update(expired_runs)
        .where(
            expired_runs.c.run_id.in_(run_ids),
            expired_runs.c.closed_at.is_(None),
            expired_runs.c.expired_at <= func.now() - SECOND_LOOK,
        )
        .values(closed_at=func.now())
    )
    return done.rowcount
