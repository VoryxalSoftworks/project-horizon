"""`forecasting.run_accuracy` (migration 5d1b7e9c3a42): each completed run's error at its decision lag."""

from __future__ import annotations

from dataclasses import asdict
from uuid import UUID

from sqlalchemy import Column, DateTime, Float, Integer, MetaData, SmallInteger, Table, Uuid, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.modules.forecasting.domain.runs import RunAccuracy

_metadata = MetaData(schema="forecasting")
run_accuracy = Table(
    "run_accuracy",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("run_id", Uuid, primary_key=True),
    Column("lag_first", SmallInteger, nullable=False),
    Column("lag_last", SmallInteger, nullable=False),
    Column("series", Integer, nullable=False),
    Column("demand", Float, nullable=False),
    Column("wape", Float),
    Column("bias", Float),
    Column("seasonal_naive_wape", Float),
    Column("seasonal_naive_bias", Float),
    Column("recorded_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)
_FIELDS = ("lag_first", "lag_last", "series", "demand", "wape", "bias", "seasonal_naive_wape", "seasonal_naive_bias")


async def record_accuracy(connection: AsyncConnection, tenant_id: UUID, run_id: UUID, accuracy: RunAccuracy) -> None:
    statement = insert(run_accuracy).values(tenant_id=tenant_id, run_id=run_id, **asdict(accuracy))
    await connection.execute(statement.on_conflict_do_nothing(index_elements=["tenant_id", "run_id"]))


async def get_accuracy(connection: AsyncConnection, run_id: UUID) -> RunAccuracy | None:
    query = select(*(run_accuracy.c[name] for name in _FIELDS)).where(run_accuracy.c.run_id == run_id)
    row = (await connection.execute(query)).mappings().first()
    return None if row is None else RunAccuracy(**{name: row[name] for name in _FIELDS})
