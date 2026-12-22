"""`forecasting.run_projections` (migration c3a9d5e7f214): the runs whose projections are loaded and checked; and
`forecasting.pruned_projections` (migration c4e8a1f6b392): the runs whose projections retention deleted."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import BigInteger, Column, DateTime, Integer, MetaData, Table, Uuid, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

_metadata = MetaData(schema="forecasting")
run_projections = Table(
    "run_projections",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("run_id", Uuid, primary_key=True),
    Column("forecast_rows", BigInteger, nullable=False),
    Column("history_files", Integer, nullable=False),
    Column("history_rows", BigInteger, nullable=False),
    Column("loaded_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)


pruned_projections = Table(
    "pruned_projections",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("run_id", Uuid, primary_key=True),
    Column("pruned_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)


@dataclass(frozen=True, slots=True)
class Loaded:
    forecast_rows: int
    history_files: int
    history_rows: int


async def get_loaded(connection: AsyncConnection, run_id: UUID) -> Loaded | None:
    query = select(
        run_projections.c.forecast_rows, run_projections.c.history_files, run_projections.c.history_rows
    ).where(run_projections.c.run_id == run_id)
    row = (await connection.execute(query)).one_or_none()
    return None if row is None else Loaded(int(row[0]), int(row[1]), int(row[2]))


async def record_loaded(connection: AsyncConnection, tenant_id: UUID, run_id: UUID, loaded: Loaded) -> None:
    """Once per run: a repeated load records nothing more."""
    statement = (
        insert(run_projections)
        .values(
            tenant_id=tenant_id,
            run_id=run_id,
            forecast_rows=loaded.forecast_rows,
            history_files=loaded.history_files,
            history_rows=loaded.history_rows,
        )
        .on_conflict_do_nothing()
    )
    await connection.execute(statement)


async def is_pruned(connection: AsyncConnection, run_id: UUID) -> bool:
    query = select(pruned_projections.c.run_id).where(pruned_projections.c.run_id == run_id)
    return (await connection.execute(query)).first() is not None


async def record_pruned(connection: AsyncConnection, tenant_id: UUID, run_ids: list[UUID]) -> None:
    if run_ids:
        rows = [{"tenant_id": tenant_id, "run_id": run_id} for run_id in run_ids]
        await connection.execute(insert(pruned_projections).values(rows).on_conflict_do_nothing())
