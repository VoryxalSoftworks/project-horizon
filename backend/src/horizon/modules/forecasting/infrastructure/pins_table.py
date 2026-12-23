"""`forecasting.run_pins` (migration 5a1c8e3d7b46): the runs that plans are built on, which retention keeps."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import Column, DateTime, MetaData, Table, Uuid, func, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

run_pins = Table(
    "run_pins",
    MetaData(schema="forecasting"),
    Column("tenant_id", Uuid, primary_key=True),
    Column("run_id", Uuid, primary_key=True),
    Column("pinned_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)


async def lock_pins(connection: AsyncConnection) -> None:
    """Until this transaction ends, no other pins one of the tenant's runs or reads which ones retention may prune."""
    await connection.execute(
        text(
            "SELECT pg_advisory_xact_lock(hashtextextended("
            "'forecasting.run_pins:' || current_setting('app.tenant_id'), 0))"
        )
    )


async def insert_pin(connection: AsyncConnection, tenant_id: UUID, run_id: UUID) -> None:
    """Pin the run; a run that has a pin keeps it."""
    await connection.execute(insert(run_pins).values(tenant_id=tenant_id, run_id=run_id).on_conflict_do_nothing())
