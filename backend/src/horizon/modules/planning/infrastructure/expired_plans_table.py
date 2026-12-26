"""`planning.expired_plans` and the functions that fill it (migration c5a8e1f4d729): the frozen plans retention
deleted. Their numbers stay used."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import Column, DateTime, Integer, MetaData, Table, Text, Uuid, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.expired import SECOND_LOOK

expired_plans = Table(
    "expired_plans",
    MetaData(schema="planning"),
    Column("tenant_id", Uuid, primary_key=True),
    Column("plan_version_id", Uuid, primary_key=True),
    Column("scope", Text, nullable=False),
    Column("version", Integer, nullable=False),
    Column("expired_at", DateTime(timezone=True), nullable=False),
    Column("closed_at", DateTime(timezone=True)),
)


@dataclass(frozen=True, slots=True)
class PastPlan:
    """A frozen plan past its period, and what holds it; None when the next pass deletes it."""

    plan_version_id: UUID
    scope: str
    version: int
    frozen_at: datetime
    held_by: str | None


async def plans_past_retention(connection: AsyncConnection) -> list[PastPlan]:
    query = text(
        "SELECT plan_version_id, scope, version, frozen_at, held_by FROM planning.frozen_plans_past_retention() "
        "ORDER BY frozen_at, plan_version_id"
    )
    return [
        PastPlan(row.plan_version_id, row.scope, row.version, row.frozen_at, row.held_by)
        for row in await connection.execute(query)
    ]


async def expire_plans(connection: AsyncConnection, max_plans: int, clock: datetime) -> tuple[int, int, int]:
    """Delete what is due: how many plans went, how many wait for the next pass, and how many runs lost their pin."""
    query = text("SELECT expired, waiting, pins FROM planning.expire_frozen_plans(:most, :clock)")
    row = (await connection.execute(query, {"most": max_plans, "clock": clock})).one()
    return int(row.expired), int(row.waiting), int(row.pins)


async def open_plans(connection: AsyncConnection) -> list[UUID]:
    """The deleted plans whose rows in ClickHouse may not all be gone."""
    query = select(expired_plans.c.plan_version_id).where(expired_plans.c.closed_at.is_(None))
    return list((await connection.execute(query.order_by(expired_plans.c.plan_version_id))).scalars())


async def close_plans(connection: AsyncConnection, plan_ids: Sequence[UUID]) -> int:
    """Close those deleted long enough ago, by the database's clock, and return how many."""
    done = await connection.execute(
        update(expired_plans)
        .where(
            expired_plans.c.plan_version_id.in_(plan_ids),
            expired_plans.c.closed_at.is_(None),
            expired_plans.c.expired_at <= func.now() - SECOND_LOOK,
        )
        .values(closed_at=func.now())
    )
    return done.rowcount
