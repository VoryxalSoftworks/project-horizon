"""Source mappings, their versions, the signed plans of agents and the last run of each mapping (migration
20261226_2100_source_mappings), inside a tenant transaction. The API's role writes the first three, and of a version it
may update only the marks of an approval. The gateway's role reads them and writes the runs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Column,
    Date,
    DateTime,
    Integer,
    LargeBinary,
    RowMapping,
    Select,
    Table,
    Text,
    Uuid,
    func,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.pagination import PageParams, paginate, query_digest
from horizon.modules.ingestion.domain.agent_plans import PlannedJob, SignedPlan
from horizon.modules.ingestion.domain.source_mappings import (
    JobReport,
    MappingStatus,
    MappingVersion,
    SourceMapping,
    SourceMappingInfo,
)
from horizon.modules.ingestion.infrastructure.tables import metadata

mappings = Table(
    "source_mappings",
    metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("agent_id", Uuid, nullable=False),
    Column("name", Text, nullable=False),
    Column("dataset", Text, nullable=False),
    Column("feeds", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("latest_version", Integer, nullable=False),
    Column("approved_version", Integer),
    Column("approvals", Integer, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
)
versions = Table(
    "source_mapping_versions",
    metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("mapping_id", Uuid, primary_key=True),
    Column("version", Integer, primary_key=True),
    Column("mapping", JSONB, nullable=False),
    Column("sha256", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("approved_at", DateTime(timezone=True)),
    Column("column_mapping_id", Uuid),
)
plans = Table(
    "agent_plans",
    metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("agent_id", Uuid, primary_key=True),
    Column("version", BigInteger, nullable=False),
    Column("document", Text, nullable=False),
    Column("signature", LargeBinary, nullable=False),
    Column("public_key", LargeBinary, nullable=False),
    Column("signed_at", DateTime(timezone=True), nullable=False),
)
runs = Table(
    "source_mapping_runs",
    metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("mapping_id", Uuid, primary_key=True),
    Column("version", Integer, nullable=False),
    Column("code", Text, nullable=False),
    Column("database_code", Text),
    Column("ran_at", DateTime(timezone=True), nullable=False),
    Column("read_through", Date),
)

_LISTED = select(
    mappings,
    runs.c.version.label("run_version"),
    runs.c.code,
    runs.c.database_code,
    runs.c.ran_at,
    runs.c.read_through,
).outerjoin(runs, (runs.c.tenant_id == mappings.c.tenant_id) & (runs.c.mapping_id == mappings.c.id))
_ACTIVE = mappings.c.status == MappingStatus.ACTIVE.value
_APPROVED: Select[tuple[UUID, int, int, Mapping[str, object], UUID | None]] = (
    select(mappings.c.id, versions.c.version, mappings.c.approvals, versions.c.mapping, versions.c.column_mapping_id)
    .join(
        versions,
        (versions.c.tenant_id == mappings.c.tenant_id)
        & (versions.c.mapping_id == mappings.c.id)
        & (versions.c.version == mappings.c.approved_version),
    )
    .where(_ACTIVE)
)


async def lock(conn: AsyncConnection, what: str, key: UUID) -> None:
    """One change at a time of a tenant's mappings, or of an agent's plan, until the transaction ends."""
    name = f"ingestion.{what}:{key}"
    await conn.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": name})


async def count(conn: AsyncConnection) -> int:
    return int((await conn.execute(select(func.count()).select_from(mappings))).scalar_one())


async def insert_mapping(
    conn: AsyncConnection, tenant_id: UUID, mapping_id: UUID, *, agent_id: UUID, name: str, mapping: SourceMapping
) -> None:
    await conn.execute(
        insert(mappings).values(
            tenant_id=tenant_id,
            id=mapping_id,
            agent_id=agent_id,
            name=name,
            dataset=mapping.dataset,
            feeds=mapping.feeds,
        )
    )
    await _insert_version(conn, tenant_id, mapping_id, 1, mapping)


async def add_version(conn: AsyncConnection, tenant_id: UUID, mapping_id: UUID, mapping: SourceMapping) -> int:
    """The next version of the mapping, whose row stays locked until the transaction ends."""
    version: int = (
        await conn.execute(
            update(mappings)
            .where(mappings.c.id == mapping_id)
            .values(latest_version=mappings.c.latest_version + 1)
            .returning(mappings.c.latest_version)
        )
    ).scalar_one()
    await _insert_version(conn, tenant_id, mapping_id, version, mapping)
    return version


async def _insert_version(
    conn: AsyncConnection, tenant_id: UUID, mapping_id: UUID, version: int, mapping: SourceMapping
) -> None:
    await conn.execute(
        insert(versions).values(
            tenant_id=tenant_id,
            mapping_id=mapping_id,
            version=version,
            mapping=mapping.as_dict(),
            sha256=mapping.sha256,
        )
    )


async def read_info(conn: AsyncConnection, mapping_id: UUID, *, for_update: bool = False) -> SourceMappingInfo | None:
    query = _LISTED.where(mappings.c.id == mapping_id)
    if for_update:
        query = query.with_for_update(of=mappings)
    row = (await conn.execute(query)).mappings().first()
    return None if row is None else _info(row)


async def list_info(conn: AsyncConnection, page: PageParams) -> tuple[list[SourceMappingInfo], str | None]:
    """One page of the tenant's mappings, the newest first."""
    digest = query_digest("source_mappings")
    rows, cursor = await paginate(conn, _LISTED, [mappings.c.id], page, query_id=digest, descending=True)
    return [_info(row._mapping) for row in rows], cursor


async def read_version(conn: AsyncConnection, mapping_id: UUID, version: int) -> MappingVersion | None:
    query = select(versions).where(versions.c.mapping_id == mapping_id, versions.c.version == version)
    row = (await conn.execute(query)).mappings().first()
    return None if row is None else _version(row)


async def list_versions(
    conn: AsyncConnection, mapping_id: UUID, page: PageParams
) -> tuple[list[MappingVersion], str | None]:
    """One page of the mapping's versions, the newest first."""
    query = select(versions).where(versions.c.mapping_id == mapping_id)
    digest = query_digest("source_mapping_versions", str(mapping_id))
    rows, cursor = await paginate(conn, query, [versions.c.version], page, query_id=digest, descending=True)
    return [_version(row._mapping) for row in rows], cursor


async def approve(conn: AsyncConnection, version: MappingVersion, *, column_mapping_id: UUID) -> None:
    """Make this version the one its agent runs. Raises `IntegrityError` when another active mapping of the tenant
    feeds the same dataset and grain. The version keeps the column mapping of its first approval."""
    await conn.execute(
        update(versions)
        .where(versions.c.mapping_id == version.mapping_id, versions.c.version == version.version)
        .values(
            approved_at=func.now(), column_mapping_id=func.coalesce(versions.c.column_mapping_id, column_mapping_id)
        )
    )
    await conn.execute(
        update(mappings)
        .where(mappings.c.id == version.mapping_id)
        .values(
            status=MappingStatus.ACTIVE.value,
            approved_version=version.version,
            approvals=mappings.c.approvals + 1,
            feeds=version.mapping.feeds,
        )
    )


async def pause(conn: AsyncConnection, mapping_id: UUID) -> bool:
    """False when the mapping was not active."""
    result = await conn.execute(
        update(mappings).where(mappings.c.id == mapping_id, _ACTIVE).values(status=MappingStatus.PAUSED.value)
    )
    return result.rowcount == 1


async def approved_jobs(conn: AsyncConnection, agent_id: UUID) -> list[PlannedJob]:
    """What the agent may run now: the approved version of each of its active mappings."""
    rows = (await conn.execute(_APPROVED.where(mappings.c.agent_id == agent_id).order_by(mappings.c.id))).all()
    return [PlannedJob(row.id, row.version, row.approvals, SourceMapping.from_dict(dict(row.mapping))) for row in rows]


async def read_approved(
    conn: AsyncConnection, agent_id: UUID, mapping_id: UUID, version: int
) -> tuple[SourceMapping, UUID] | None:
    """The mapping and its column mapping, if this version is the one that this agent may run now."""
    query = _APPROVED.where(
        mappings.c.agent_id == agent_id, mappings.c.id == mapping_id, mappings.c.approved_version == version
    )
    row = (await conn.execute(query)).first()
    if row is None:
        return None
    assert row.column_mapping_id is not None  # an approved version has one
    return SourceMapping.from_dict(dict(row.mapping)), row.column_mapping_id


async def plan_version(conn: AsyncConnection, agent_id: UUID) -> int | None:
    found: int | None = (
        await conn.execute(select(plans.c.version).where(plans.c.agent_id == agent_id))
    ).scalar_one_or_none()
    return found


async def write_plan(conn: AsyncConnection, tenant_id: UUID, agent_id: UUID, plan: SignedPlan) -> None:
    content = {
        "version": plan.version,
        "document": plan.document,
        "signature": plan.signature,
        "public_key": plan.public_key,
        "signed_at": plan.signed_at,
    }
    statement = insert(plans).values(tenant_id=tenant_id, agent_id=agent_id, **content)
    await conn.execute(statement.on_conflict_do_update(index_elements=["tenant_id", "agent_id"], set_=content))


async def read_plan(conn: AsyncConnection, agent_id: UUID) -> SignedPlan | None:
    row = (await conn.execute(select(plans).where(plans.c.agent_id == agent_id))).mappings().first()
    if row is None:
        return None
    return SignedPlan(row["version"], row["document"], row["signature"], row["public_key"], row["signed_at"])


async def write_runs(
    conn: AsyncConnection, tenant_id: UUID, agent_id: UUID, reports: Mapping[UUID, JobReport], *, now: datetime
) -> None:
    """Keep the last run of each mapping of this agent. A mapping that is not the agent's is left out, and a report
    equal to the stored one writes nothing."""
    owned = select(mappings.c.id).where(mappings.c.agent_id == agent_id, mappings.c.id.in_(list(reports)))
    found: Sequence[UUID] = (await conn.execute(owned)).scalars().all()
    if not found:
        return
    values = [
        {
            "tenant_id": tenant_id,
            "mapping_id": mapping_id,
            "version": reports[mapping_id].version,
            "code": reports[mapping_id].code,
            "database_code": reports[mapping_id].database_code,
            "ran_at": min(reports[mapping_id].at, now),
            "read_through": reports[mapping_id].read_through,
        }
        for mapping_id in sorted(found)
    ]
    statement = insert(runs).values(values)
    names = ("version", "code", "database_code", "ran_at", "read_through")
    changed = or_(*(runs.c[name].is_distinct_from(statement.excluded[name]) for name in names))
    await conn.execute(
        statement.on_conflict_do_update(
            index_elements=["tenant_id", "mapping_id"],
            set_={name: statement.excluded[name] for name in names},
            where=changed,
        )
    )


def _info(row: RowMapping) -> SourceMappingInfo:
    return SourceMappingInfo(
        id=row["id"],
        name=row["name"],
        agent_id=row["agent_id"],
        dataset=row["dataset"],
        status=MappingStatus(row["status"]),
        latest_version=row["latest_version"],
        approved_version=row["approved_version"],
        created_at=row["created_at"],
        last_run=None
        if row["code"] is None
        else JobReport(row["code"], row["run_version"], row["ran_at"], row["database_code"], row["read_through"]),
    )


def _version(row: RowMapping) -> MappingVersion:
    return MappingVersion(
        mapping_id=row["mapping_id"],
        version=row["version"],
        mapping=SourceMapping.from_dict(row["mapping"]),
        sha256=row["sha256"],
        created_at=row["created_at"],
        approved_at=row["approved_at"],
    )
