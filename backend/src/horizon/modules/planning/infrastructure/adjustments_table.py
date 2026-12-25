"""`planning.adjustments` and `planning.adjustment_folds` (migrations 9b2d5f7a1c38 and 4e8a1c6d9f27). Every function
runs inside a tenant transaction."""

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
from sqlalchemy.dialects.postgresql import insert as upsert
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
    Column("undoes", Integer),
)
folds = Table(
    "adjustment_folds",
    MetaData(schema="planning"),
    Column("tenant_id", Uuid, primary_key=True),
    Column("plan_version_id", Uuid, primary_key=True),
    Column("seq", Integer, primary_key=True),
    Column("series", Integer, nullable=False),
)
_PENDING = adjustments.c.status == EditStatus.PENDING.value


def _edit(row: RowMapping) -> Edit:
    scope = tuple(Filter(Level(Hierarchy(one["hierarchy"]), one["level"]), tuple(one["codes"])) for one in row["scope"])
    demand_type = None if row["demand_type"] is None else DemandType(row["demand_type"])
    change = Change(
        Operation(row["operation"]), row["value"], scope, row["first_period"], row["last_period"], demand_type
    )
    kept = ("id", "plan_version_id", "seq", "base_seq", "reason", "created_by", "created_at")
    ended = ("series", "delta", "error_code", "ended_at", "undoes")
    return Edit(change=change, status=EditStatus(row["status"]), **{name: row[name] for name in (*kept, *ended)})


async def progress(connection: AsyncConnection, plan_version_id: UUID) -> Progress:
    of_version = adjustments.c.plan_version_id == plan_version_id
    failed = adjustments.c.status == EditStatus.FAILED.value
    query = select(
        func.coalesce(func.max(adjustments.c.seq), 0).label("last"),
        func.min(adjustments.c.seq).filter(_PENDING).label("waiting"),
        func.array_agg(adjustments.c.seq).filter(failed).label("failed"),
        select(func.coalesce(func.max(folds.c.seq), 0))
        .where(folds.c.plan_version_id == plan_version_id)
        .scalar_subquery()
        .label("folded"),
        func.coalesce(func.max(func.abs(adjustments.c.delta)), 0.0).label("largest"),
    ).where(of_version)
    row = (await connection.execute(query)).one()
    seq = row.last if row.waiting is None else row.waiting - 1
    return Progress(seq, tuple(sorted(row.failed or ())), row.last, row.folded, row.largest)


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
    undoes: int | None = None,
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
        "undoes": undoes,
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


async def get_edit(
    connection: AsyncConnection, plan_version_id: UUID, *, id_: UUID | None = None, seq: int | None = None
) -> Edit | None:
    """The version's edit with this id or this `seq`."""
    which = adjustments.c.seq == seq if id_ is None else adjustments.c.id == id_
    query = select(adjustments).where(adjustments.c.plan_version_id == plan_version_id, which)
    row = (await connection.execute(query)).mappings().one_or_none()
    return None if row is None else _edit(row)


async def applied_edits(connection: AsyncConnection, plan_version_id: UUID) -> list[Edit]:
    """In order."""
    query = select(adjustments).where(
        adjustments.c.plan_version_id == plan_version_id, adjustments.c.status == EditStatus.APPLIED.value
    )
    return [_edit(row) for row in (await connection.execute(query.order_by(adjustments.c.seq))).mappings()]


async def largest_before(connection: AsyncConnection, plan_version_id: UUID, seq: int) -> float:
    """`Progress.largest` of the edits before `seq`, for one that is applied again."""
    query = select(func.coalesce(func.max(func.abs(adjustments.c.delta)), 0.0)).where(
        adjustments.c.plan_version_id == plan_version_id, adjustments.c.seq < seq
    )
    return float((await connection.execute(query)).scalar_one())


async def rows_to_fold(connection: AsyncConnection, plan_version_id: UUID, done: Progress) -> int:
    """How many rows the applied edits after the last fold have, one per edit and series it changed."""
    query = select(func.coalesce(func.sum(adjustments.c.series), 0)).where(
        adjustments.c.plan_version_id == plan_version_id,
        adjustments.c.seq > done.folded,
        adjustments.c.seq <= done.seq,
    )
    return int((await connection.execute(query)).scalar_one())


async def fold_before(connection: AsyncConnection, plan_version_id: UUID, seq: int) -> tuple[int, int]:
    """The `seq` of the last fold of the version that has no edit after `seq`, and how many series it has; zeros when
    there is none."""
    query = (
        select(folds.c.seq, folds.c.series)
        .where(folds.c.plan_version_id == plan_version_id, folds.c.seq <= seq)
        .order_by(folds.c.seq.desc())
        .limit(1)
    )
    found = (await connection.execute(query)).one_or_none()
    return (0, 0) if found is None else (found.seq, found.series)


async def record_fold(
    connection: AsyncConnection, tenant_id: UUID, plan_version_id: UUID, seq: int, series: int
) -> None:
    """Once: the serving store has the version's edits up to `seq` added up."""
    values = {"tenant_id": tenant_id, "plan_version_id": plan_version_id, "seq": seq, "series": series}
    await connection.execute(upsert(folds).values(values).on_conflict_do_nothing())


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
