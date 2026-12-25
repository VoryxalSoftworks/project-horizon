"""`inventory.segmentation_settings`: every version of a tenant's settings, under its RLS. Rows are only inserted, so
a run finds the version it was made with."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import Column, DateTime, Float, MetaData, Table, Uuid, func, insert, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.modules.inventory.domain.segmentation import SegmentationSettings

metadata = MetaData(schema="inventory")
segmentation_settings = Table(
    "segmentation_settings",
    metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("a_share", Float, nullable=False),
    Column("b_share", Float, nullable=False),
    Column("x_limit", Float, nullable=False),
    Column("y_limit", Float, nullable=False),
    Column("service_levels", JSONB, nullable=False),
    Column("recorded_at", DateTime(timezone=True), nullable=False),
)


async def lock_settings(connection: AsyncConnection, tenant_id: UUID) -> None:
    """Let one save of the tenant's settings compare and insert at a time, until this transaction ends."""
    key = f"inventory.segmentation_settings:{tenant_id}"
    await connection.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})


async def read_settings(connection: AsyncConnection, before: datetime | None = None) -> SegmentationSettings:
    """The tenant's last settings, or the last recorded before `before`; the defaults without any."""
    table = segmentation_settings
    query = select(table).order_by(table.c.recorded_at.desc(), table.c.id.desc()).limit(1)
    if before is not None:
        query = query.where(table.c.recorded_at < before)
    row = (await connection.execute(query)).mappings().one_or_none()
    if row is None:
        return SegmentationSettings()
    return SegmentationSettings(
        row["a_share"], row["b_share"], row["x_limit"], row["y_limit"], dict(row["service_levels"])
    )


async def insert_settings(
    connection: AsyncConnection, tenant_id: UUID, settings_id: UUID, settings: SegmentationSettings
) -> None:
    await connection.execute(
        insert(segmentation_settings).values(
            tenant_id=tenant_id,
            id=settings_id,
            a_share=settings.a_share,
            b_share=settings.b_share,
            x_limit=settings.x_limit,
            y_limit=settings.y_limit,
            service_levels=dict(settings.service_levels),
            recorded_at=func.clock_timestamp(),  # after the lock: close to the commit
        )
    )
