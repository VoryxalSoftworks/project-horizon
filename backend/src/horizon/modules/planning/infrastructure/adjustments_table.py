"""`planning.adjustments` (migration 9b2d5f7a1c38). Every function runs inside a tenant transaction."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy import (
    Column,
    Date,
    DateTime,
    Float,
    Integer,
    MetaData,
    RowMapping,
    Table,
    Text,
    Uuid,
    func,
    insert,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.pagination import PageParams, paginate, query_digest
from horizon.modules.planning.domain.demand_types import DemandType
from horizon.modules.planning.domain.edits import Change, Edit, EditStatus, Operation, Progress
from horizon.modules.planning.domain.grid import Filter, Hierarchy, Level

adjustments = Table(
    "adjustments",
    MetaData(schema="planning"),
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("plan_version_id", Uuid, nullable=False),
    Column("seq", Integer, nullable=False),
    Column("base_seq", Integer, nullable=False),
    Column("operation", Text, nullable=False),
    Column("value", Float, nullable=False),
    Column("scope", JSONB, nullable=False),
    Column("first_period", Date, nullable=False),
    Column("last_period", Date, nullable=False),
    Column("demand_type", Text),
    Column("reason", Text, nullable=False),
    Column("created_by", Text, nullable=False),
    Column("created_at", DateTime(timezone=True)),
    Column("status", Text),
    Column("series", Integer),
    Column("delta", Float),
    Column("error_code", Text),
    Column("ended_at", DateTime(timezone=True)),
)
_PENDING = adjustments.c.status == EditStatus.PENDING.value


def _edit(row: RowMapping) -> Edit:
    scope = tuple(Filter(Level(Hierarchy(one["hierarchy"]), one["level"]), tuple(one["codes"])) for one in row["scope"])
    demand_type = None if row["demand_type"] is None else DemandType(row["demand_type"])
    change = Change(
        Operation(row["operation"]), row["value"], scope, row["first_period"], row["last_period"], demand_type
    )
    kept = ("id", "plan_version_id", "seq", "base_seq", "reason", "created_by", "created_at")
    ended = ("series", "delta", "error_code", "ended_at")
    return Edit(change=change, status=EditStatus(row["status"]), **{name: row[name] for name in (*kept, *ended)})


async def progress(connection: AsyncConnection, plan_version_id: UUID) -> Progress:
    of_version = adjustments.c.plan_version_id == plan_version_id
    failed = adjustments.c.status == EditStatus.FAILED.value
    query = select(
        func.coalesce(func.max(adjustments.c.seq), 0).label("last"),
        func.min(adjustments.c.seq).filter(_PENDING).label("waiting"),
        func.array_agg(adjustments.c.seq).filter(failed).label("failed"),
    ).where(of_version)
    row = (await connection.execute(query)).one()
    return Progress(row.last if row.waiting is None else row.waiting - 1, tuple(sorted(row.failed or ())), row.last)


async def insert_edit(
    connection: AsyncConnection,
    tenant_id: UUID,
    plan_version_id: UUID,
    change: Change,
    *,
    id_: UUID,
    seq: int,
    base_seq: int,
    reason: str,
    by: str,
) -> Edit:
    """The version's next edit. Under `versions_table.lock_version`."""
    scope: list[Mapping[str, Any]] = [
        {"hierarchy": one.at.hierarchy.value, "level": one.at.level, "codes": list(one.codes)} for one in change.scope
    ]
    values = {
        "id": id_,
        "plan_version_id": plan_version_id,
        "seq": seq,
        "base_seq": base_seq,
        "operation": change.operation.value,
        "value": change.value,
        "scope": scope,
        "first_period": change.first,
        "last_period": change.last,
        "demand_type": change.demand_type,
        "reason": reason,
        "created_by": by,
    }
    await connection.execute(insert(adjustments).values(tenant_id=tenant_id, **values))
    row = (await connection.execute(select(adjustments).where(adjustments.c.id == id_))).mappings().one()
    return _edit(row)


async def edits_after(
    connection: AsyncConnection, plan_version_id: UUID, seq: int, first: date, last: date
) -> list[Edit]:
    """The edits after `seq` that did or will change something in the periods from `first` to `last`, in order."""
    query = select(adjustments).where(
        adjustments.c.plan_version_id == plan_version_id,
        adjustments.c.seq > seq,
        adjustments.c.status != EditStatus.FAILED.value,
        adjustments.c.first_period <= last,
        adjustments.c.last_period >= first,
    )
    return [_edit(row) for row in (await connection.execute(query.order_by(adjustments.c.seq))).mappings()]


async def next_pending(connection: AsyncConnection, plan_version_id: UUID, up_to: int) -> Edit | None:
    query = select(adjustments).where(
        adjustments.c.plan_version_id == plan_version_id, _PENDING, adjustments.c.seq <= up_to
    )
    row = (await connection.execute(query.order_by(adjustments.c.seq).limit(1))).mappings().first()
    return None if row is None else _edit(row)


async def end_edit(connection: AsyncConnection, edit_id: UUID, status: EditStatus, **result: object) -> None:
    """Once: an edit that another attempt ended stays as that one left it."""
    await connection.execute(
        update(adjustments)
        .where(adjustments.c.id == edit_id, _PENDING)
        .values(status=status.value, ended_at=func.now(), **result)
    )


async def read_page(
    connection: AsyncConnection, plan_version_id: UUID, page: PageParams
) -> tuple[list[Edit], str | None]:
    """One page of the version's edits, the newest first."""
    rows, cursor = await paginate(
        connection,
        select(adjustments).where(adjustments.c.plan_version_id == plan_version_id),
        [adjustments.c.seq],
        page,
        query_id=query_digest("planning.adjustments", str(plan_version_id)),
        descending=True,
    )
    return [_edit(row._mapping) for row in rows], cursor
