"""`ingestion.agents` (migration 5e7a3c9d2b81) and the counts behind the agents' quotas. Every function runs inside
a tenant transaction (horizon.core.unit_of_work): RLS keeps each call to the bound tenant's rows."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    Column,
    DateTime,
    MetaData,
    RowMapping,
    Table,
    Text,
    Uuid,
    func,
    literal_column,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql.elements import ColumnElement

from horizon.modules.ingestion.domain.agents import Agent, AgentStatus, Usage
from horizon.modules.ingestion.domain.uploads import BatchStatus, UploadStatus
from horizon.modules.ingestion.infrastructure.tables import batches, uploads

agents = Table(
    "agents",
    MetaData(schema="ingestion"),
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("name", Text, nullable=False),
    Column("certificate_sha256", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("version", Text),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("last_seen_at", DateTime(timezone=True)),
    Column("revoked_at", DateTime(timezone=True)),
)

_OPEN_BATCHES = (BatchStatus.STAGING.value, BatchStatus.STAGED.value)
_MIDNIGHT_UTC: ColumnElement[datetime] = literal_column(
    "date_trunc('day', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'", DateTime(timezone=True)
)


async def insert_agent(
    conn: AsyncConnection, tenant_id: UUID, agent_id: UUID, *, name: str, certificate_sha256: str
) -> Agent:
    row = (
        (
            await conn.execute(
                insert(agents)
                .values(tenant_id=tenant_id, id=agent_id, name=name, certificate_sha256=certificate_sha256)
                .returning(agents)
            )
        )
        .mappings()
        .one()
    )
    return _agent(row)


async def read_agent(conn: AsyncConnection, agent_id: UUID) -> Agent | None:
    row = (await conn.execute(select(agents).where(agents.c.id == agent_id))).mappings().first()
    return None if row is None else _agent(row)


async def revoke(conn: AsyncConnection, agent_id: UUID) -> bool:
    """False when the agent is not found or already revoked."""
    result = await conn.execute(
        update(agents)
        .where(agents.c.id == agent_id, agents.c.status == AgentStatus.ACTIVE.value)
        .values(status=AgentStatus.REVOKED.value, revoked_at=func.now())
    )
    return result.rowcount == 1


async def mark_seen(conn: AsyncConnection, agent_id: UUID, *, version: str | None) -> None:
    values: dict[str, object] = {"last_seen_at": func.now()}
    if version is not None:
        values["version"] = version
    await conn.execute(update(agents).where(agents.c.id == agent_id).values(**values))


async def lock_quotas(conn: AsyncConnection, tenant_id: UUID) -> None:
    """Let one request of the tenant count and spend its quotas at a time, until this transaction ends: two
    agents cannot both take the last slot. An advisory lock, since nothing here is one row to lock."""
    key = f"ingestion.agent_quotas:{tenant_id}"
    await conn.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})


async def usage(conn: AsyncConnection, *, upload_url_seconds: int) -> Usage:
    """The tenant's open uploads (a file still awaited while its URL works, or a batch still staging) and the
    declared bytes of the uploads asked for since 00:00 UTC."""
    awaited = select(func.count()).where(
        uploads.c.status == UploadStatus.AWAITING_FILE.value,
        uploads.c.created_at > func.now() - func.make_interval(0, 0, 0, 0, 0, 0, upload_url_seconds),
    )
    staging = select(func.count()).where(batches.c.status.in_(_OPEN_BATCHES))
    today = select(func.coalesce(func.sum(uploads.c.size), 0)).where(uploads.c.created_at >= _MIDNIGHT_UTC)
    row = (
        await conn.execute(
            select(
                awaited.scalar_subquery().label("awaited"),
                staging.scalar_subquery().label("staging"),
                today.scalar_subquery().label("today"),
            )
        )
    ).one()
    return Usage(open_uploads=int(row.awaited) + int(row.staging), bytes_today=int(row.today))


def _agent(row: RowMapping) -> Agent:
    return Agent(
        id=row["id"],
        name=row["name"],
        certificate_sha256=row["certificate_sha256"],
        status=AgentStatus(row["status"]),
        version=row["version"],
        created_at=row["created_at"],
        last_seen_at=row["last_seen_at"],
    )
