"""`ingestion.agents` (migrations 5e7a3c9d2b81 and e8b3c5d1f720) and the counts behind the agents' quotas. Every
function runs inside a tenant transaction (horizon.core.unit_of_work): RLS keeps each call to the bound tenant's
rows."""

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

from horizon.core.http.pagination import PageParams, paginate, query_digest
from horizon.core.tenant_status import is_active
from horizon.modules.ingestion.domain.agents import Agent, AgentInfo, AgentStatus, Usage
from horizon.modules.ingestion.domain.uploads import BatchStatus, UploadStatus
from horizon.modules.ingestion.infrastructure.tables import batches, uploads

agents = Table(
    "agents",
    MetaData(schema="ingestion"),
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("name", Text, nullable=False),
    Column("certificate_sha256", Text),
    Column("status", Text, nullable=False),
    Column("version", Text),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("last_seen_at", DateTime(timezone=True)),
    Column("revoked_at", DateTime(timezone=True)),
    Column("certificate_expires_at", DateTime(timezone=True)),
    Column("next_certificate_sha256", Text),
    Column("next_certificate_expires_at", DateTime(timezone=True)),
    Column("enrolment_code_sha256", Text),
    Column("enrolment_expires_at", DateTime(timezone=True)),
)

# What the API's role may read of an agent, and all that it is ever asked for (migration 9c4e7b1d3f58).
_INFO = (
    agents.c.id,
    agents.c.name,
    agents.c.status,
    agents.c.version,
    agents.c.last_seen_at,
    agents.c.certificate_expires_at,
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


async def insert_pending(
    conn: AsyncConnection, tenant_id: UUID, agent_id: UUID, *, name: str, code_sha256: str, expires_at: datetime
) -> None:
    """A pending agent: the API's role inserts it and reads nothing back (it holds column privileges only)."""
    await conn.execute(
        insert(agents).values(
            tenant_id=tenant_id,
            id=agent_id,
            name=name,
            status=AgentStatus.PENDING.value,
            enrolment_code_sha256=code_sha256,
            enrolment_expires_at=expires_at,
        )
    )


async def take_enrolment(conn: AsyncConnection, code_sha256: str) -> Agent | None:
    """The pending agent whose code this is, if the code still works and the tenant is active, locked until the
    transaction ends: two requests with one code cannot both enrol."""
    row = (
        (
            await conn.execute(
                select(agents)
                .where(
                    agents.c.enrolment_code_sha256 == code_sha256,
                    agents.c.status == AgentStatus.PENDING.value,
                    agents.c.enrolment_expires_at > func.now(),
                    is_active(agents.c.tenant_id),
                )
                .with_for_update()
            )
        )
        .mappings()
        .first()
    )
    return None if row is None else _agent(row)


async def activate(conn: AsyncConnection, agent_id: UUID, *, sha256: str, expires_at: datetime) -> None:
    """The agent's first certificate: it becomes active, and its code is spent."""
    await conn.execute(
        update(agents)
        .where(agents.c.id == agent_id, agents.c.status == AgentStatus.PENDING.value)
        .values(
            status=AgentStatus.ACTIVE.value,
            certificate_sha256=sha256,
            certificate_expires_at=expires_at,
            enrolment_code_sha256=None,
            enrolment_expires_at=None,
        )
    )


async def set_next(conn: AsyncConnection, agent_id: UUID, *, sha256: str, expires_at: datetime) -> bool:
    """Record the certificate a rotation signed, replacing one signed before and never used. False when the
    agent is not active any more."""
    result = await conn.execute(
        update(agents)
        .where(agents.c.id == agent_id, agents.c.status == AgentStatus.ACTIVE.value)
        .values(next_certificate_sha256=sha256, next_certificate_expires_at=expires_at)
    )
    return result.rowcount == 1


async def switch_certificate(conn: AsyncConnection, agent_id: UUID, sha256: str) -> bool:
    """The rotated certificate becomes the current one; the old one acts for nobody from now on."""
    result = await conn.execute(
        update(agents)
        .where(
            agents.c.id == agent_id,
            agents.c.status == AgentStatus.ACTIVE.value,
            agents.c.next_certificate_sha256 == sha256,
        )
        .values(
            certificate_sha256=agents.c.next_certificate_sha256,
            certificate_expires_at=agents.c.next_certificate_expires_at,
            next_certificate_sha256=None,
            next_certificate_expires_at=None,
        )
    )
    return result.rowcount == 1


async def read_agent(conn: AsyncConnection, agent_id: UUID) -> Agent | None:
    row = (await conn.execute(select(agents).where(agents.c.id == agent_id))).mappings().first()
    return None if row is None else _agent(row)


async def read_working_agent(conn: AsyncConnection, agent_id: UUID) -> Agent | None:
    """The agent, unless its tenant is not active (being closed, ADR-0026): it then acts for nobody."""
    query = select(agents).where(agents.c.id == agent_id, is_active(agents.c.tenant_id))
    row = (await conn.execute(query)).mappings().first()
    return None if row is None else _agent(row)


async def list_info(conn: AsyncConnection, page: PageParams) -> tuple[list[AgentInfo], str | None]:
    """One page of the tenant's agents, the newest first: their ids are ordered by time."""
    rows, cursor = await paginate(
        conn, select(*_INFO), [agents.c.id], page, query_id=query_digest("agents"), descending=True
    )
    return [_info(row._mapping) for row in rows], cursor


async def read_info(conn: AsyncConnection, agent_id: UUID) -> AgentInfo | None:
    row = (await conn.execute(select(*_INFO).where(agents.c.id == agent_id))).mappings().first()
    return None if row is None else _info(row)


async def revoke(conn: AsyncConnection, agent_id: UUID) -> bool | None:
    """Whether this call revoked the agent: False when it was revoked before, None when there is no such agent. Its
    certificates and its code act for nobody once the transaction ends. The API's role changes an agent only here."""
    revoked: bool | None = (await conn.execute(select(func.ingestion.revoke_agent(agent_id)))).scalar_one()
    return revoked


async def mark_seen(conn: AsyncConnection, agent_id: UUID, *, version: str | None) -> None:
    values: dict[str, object] = {"last_seen_at": func.now()}
    if version is not None:
        values["version"] = version
    active = agents.c.status == AgentStatus.ACTIVE.value  # a revoked agent is not seen any more
    await conn.execute(update(agents).where(agents.c.id == agent_id, active).values(**values))


async def lock_quotas(conn: AsyncConnection, tenant_id: UUID) -> None:
    """Let one request of the tenant count and spend its quotas at a time, until this transaction ends: two
    agents cannot both take the last slot. An advisory lock, since nothing here is one row to lock."""
    key = f"ingestion.agent_quotas:{tenant_id}"
    await conn.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})


async def usage(conn: AsyncConnection, *, upload_url_seconds: int) -> Usage:
    """The tenant's open uploads (a file still awaited while its URL works, or the URL of its last part, or a batch
    still staging) and the declared bytes of the uploads asked for since 00:00 UTC."""
    first_url = uploads.c.created_at + func.make_interval(0, 0, 0, 0, 0, 0, upload_url_seconds)
    awaited = select(func.count()).where(
        uploads.c.status == UploadStatus.AWAITING_FILE.value,
        func.coalesce(uploads.c.url_expires_at, first_url) > func.now(),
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


def _info(row: RowMapping) -> AgentInfo:
    return AgentInfo(
        id=row["id"],
        name=row["name"],
        status=AgentStatus(row["status"]),
        version=row["version"],
        last_seen_at=row["last_seen_at"],
        certificate_expires_at=row["certificate_expires_at"],
    )


def _agent(row: RowMapping) -> Agent:
    return Agent(
        id=row["id"],
        name=row["name"],
        certificate_sha256=row["certificate_sha256"],
        status=AgentStatus(row["status"]),
        version=row["version"],
        created_at=row["created_at"],
        last_seen_at=row["last_seen_at"],
        certificate_expires_at=row["certificate_expires_at"],
        next_certificate_sha256=row["next_certificate_sha256"],
    )
