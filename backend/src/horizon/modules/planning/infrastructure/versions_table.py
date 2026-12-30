"""`planning.plan_versions` and `planning.plan_version_hierarchies` (migration 5a1c8e3d7b46). Every function runs
inside a tenant transaction."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy import (
    Column,
    DateTime,
    Integer,
    MetaData,
    RowMapping,
    Select,
    Table,
    Text,
    Uuid,
    func,
    insert,
    select,
    text,
    update,
)
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.pagination import PageParams, paginate, query_digest
from horizon.modules.planning.domain.versions import Move, PlanStatus, PlanVersion
from horizon.modules.planning.infrastructure import grid_loads_table
from horizon.modules.planning.infrastructure.expired_plans_table import expired_plans

_metadata = MetaData(schema="planning")
plan_versions = Table(
    "plan_versions",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("scope", Text, nullable=False),
    Column("version", Integer, nullable=False),
    Column("name", Text, nullable=False),
    Column("run_id", Uuid, nullable=False),
    Column("based_on", Uuid),
    Column("created_by", Text, nullable=False),
    Column("created_at", DateTime(timezone=True)),
    Column("status", Text),
    Column("revision", Integer),
    Column("submitted_at", DateTime(timezone=True)),
    Column("submitted_by", Text),
    Column("published_at", DateTime(timezone=True)),
    Column("published_by", Text),
    Column("freezes_at", DateTime(timezone=True)),  # the database writes it with the publication
    Column("superseded_at", DateTime(timezone=True)),
    Column("frozen_at", DateTime(timezone=True)),
    Column("frozen_by", Text),
)
plan_version_hierarchies = Table(
    "plan_version_hierarchies",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("plan_version_id", Uuid, primary_key=True),
    Column("hierarchy", Text, primary_key=True),
    Column("version", Integer, nullable=False),
    Column("hierarchy_version_id", Uuid, nullable=False),
)
_STAMPS = {Move.SUBMIT: "submitted", Move.PUBLISH: "published", Move.FREEZE: "frozen"}  # reopening leaves none


def _versions() -> Select[Any]:
    pinned = plan_version_hierarchies
    hierarchies = (
        select(func.jsonb_object_agg(pinned.c.hierarchy, pinned.c.version))
        .where(pinned.c.tenant_id == plan_versions.c.tenant_id, pinned.c.plan_version_id == plan_versions.c.id)
        .scalar_subquery()
    )
    loads = grid_loads_table.grid_loads
    types = (
        select(loads.c.demand_types)
        .where(
            loads.c.tenant_id == plan_versions.c.tenant_id,
            loads.c.kind == grid_loads_table.RUN,
            loads.c.target_id == plan_versions.c.run_id,
        )
        .scalar_subquery()
    )
    return select(plan_versions, hierarchies.label("hierarchies"), types.label("demand_types"))


def _version(row: RowMapping) -> PlanVersion:
    values = {name: value for name, value in row.items() if name != "tenant_id"}
    return PlanVersion(
        **{
            **values,
            "status": PlanStatus(row["status"]),
            "hierarchies": dict(sorted((row["hierarchies"] or {}).items())),
            "demand_types": grid_loads_table.demand_types(row["demand_types"]),
        }
    )


async def lock_scope(connection: AsyncConnection, tenant_id: UUID, scope: str) -> None:
    """Until this transaction ends, no other creates or moves a version of the scope."""
    key = f"planning.plan_versions:{tenant_id}:{scope}"
    await connection.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})


async def lock_version(connection: AsyncConnection, plan_version_id: UUID) -> None:
    """Until this transaction ends, no other edits the version or moves it."""
    await connection.execute(select(plan_versions.c.id).where(plan_versions.c.id == plan_version_id).with_for_update())


async def next_number(connection: AsyncConnection, scope: str) -> int:
    """The number of the scope's next version, never that of a deleted one. Under `lock_scope`."""
    kept = select(func.max(plan_versions.c.version)).where(plan_versions.c.scope == scope)
    deleted = select(func.max(expired_plans.c.version)).where(expired_plans.c.scope == scope)
    query = select(func.coalesce(func.greatest(kept.scalar_subquery(), deleted.scalar_subquery()), 0) + 1)
    number: int = (await connection.execute(query)).scalar_one()
    return number


async def insert_version(connection: AsyncConnection, tenant_id: UUID, values: Mapping[str, object]) -> None:
    await connection.execute(insert(plan_versions).values(tenant_id=tenant_id, **values))


async def insert_hierarchies(
    connection: AsyncConnection, tenant_id: UUID, plan_version_id: UUID, latest: Mapping[str, tuple[UUID, int]]
) -> None:
    rows = [
        {
            "tenant_id": tenant_id,
            "plan_version_id": plan_version_id,
            "hierarchy": hierarchy,
            "version": number,
            "hierarchy_version_id": version_id,
        }
        for hierarchy, (version_id, number) in latest.items()
    ]
    if rows:
        await connection.execute(insert(plan_version_hierarchies), rows)


async def get_version(connection: AsyncConnection, plan_version_id: UUID) -> PlanVersion | None:
    row = (await connection.execute(_versions().where(plan_versions.c.id == plan_version_id))).mappings().first()
    return None if row is None else _version(row)


async def hierarchy_version_ids(connection: AsyncConnection, plan_version_id: UUID) -> dict[str, UUID]:
    """The hierarchy versions the plan version was made with, by the hierarchy's name."""
    made_with = plan_version_hierarchies
    query = select(made_with.c.hierarchy, made_with.c.hierarchy_version_id).where(
        made_with.c.plan_version_id == plan_version_id
    )
    return {row.hierarchy: row.hierarchy_version_id for row in await connection.execute(query)}


async def made_with(connection: AsyncConnection, plan_version_id: UUID) -> dict[str, tuple[UUID, int]]:
    """The hierarchy versions the plan version was made with, as `insert_hierarchies` takes them."""
    table = plan_version_hierarchies
    query = select(table.c.hierarchy, table.c.hierarchy_version_id, table.c.version).where(
        table.c.plan_version_id == plan_version_id
    )
    return {row.hierarchy: (row.hierarchy_version_id, row.version) for row in await connection.execute(query)}


async def published_version(connection: AsyncConnection, scope: str) -> PlanVersion | None:
    query = _versions().where(plan_versions.c.scope == scope, plan_versions.c.status == PlanStatus.PUBLISHED.value)
    row = (await connection.execute(query)).mappings().first()
    return None if row is None else _version(row)


async def last_published_id(connection: AsyncConnection, scope: str | None) -> UUID | None:
    """The scope's version that was published last, or that of any scope, also once it is frozen: a plan freezes as its
    first period begins, and the next one may not be published by then."""
    published = [PlanStatus.PUBLISHED.value, PlanStatus.FROZEN.value]
    query = (
        select(plan_versions.c.id)
        .where(plan_versions.c.status.in_(published))
        .order_by(plan_versions.c.published_at.desc(), plan_versions.c.version.desc())
        .limit(1)
    )
    if scope is not None:
        query = query.where(plan_versions.c.scope == scope)
    found: UUID | None = (await connection.execute(query)).scalar()
    return found


async def move_version(connection: AsyncConnection, version: PlanVersion, move: Move, to: PlanStatus, by: str) -> None:
    """Under `lock_scope`, with `version` read after it."""
    stamp = _STAMPS.get(move)
    stamps = {} if stamp is None else {f"{stamp}_at": func.now(), f"{stamp}_by": by}
    await _update(connection, version, to, stamps)


async def freeze_due(connection: AsyncConnection, plan_version_id: UUID, by: str) -> bool:
    """Freeze a published version whose time has come, by the database's clock: whether it did. The worker's only way
    to change a version."""
    query = text("SELECT planning.freeze_due_plan(:version, :by)")
    return bool((await connection.execute(query, {"version": plan_version_id, "by": by})).scalar_one())


async def supersede_version(connection: AsyncConnection, version: PlanVersion) -> None:
    """Under `lock_scope`, with `version` read after it."""
    await _update(connection, version, PlanStatus.SUPERSEDED, {"superseded_at": func.now()})


async def _update(
    connection: AsyncConnection, version: PlanVersion, to: PlanStatus, stamps: Mapping[str, object]
) -> None:
    await connection.execute(
        update(plan_versions)
        .where(plan_versions.c.id == version.id)
        .values(status=to.value, revision=version.revision + 1, **stamps)
    )


async def read_page(
    connection: AsyncConnection, page: PageParams, *, scope: str | None, status: PlanStatus | None
) -> tuple[list[PlanVersion], str | None]:
    """One page of the tenant's versions, the newest first."""
    query = _versions()
    if scope is not None:
        query = query.where(plan_versions.c.scope == scope)
    if status is not None:
        query = query.where(plan_versions.c.status == status.value)
    rows, cursor = await paginate(
        connection,
        query,
        [plan_versions.c.created_at, plan_versions.c.id],
        page,
        query_id=query_digest("planning.plan-versions", scope or "", status.value if status else ""),
        descending=True,
    )
    return [_version(row._mapping) for row in rows], cursor
