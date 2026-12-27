"""`planning.adjustments` and `planning.adjustment_folds` (migrations 9b2d5f7a1c38, 4e8a1c6d9f27, a4f8d2c6b173,
7c3e9a1d5f84 and 2f8c6a1e9b35). Every function runs inside a tenant transaction."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import (
    ARRAY,
    Column,
    Date,
    DateTime,
    Float,
    Integer,
    Interval,
    MetaData,
    RowMapping,
    Table,
    Text,
    Uuid,
    and_,
    func,
    insert,
    or_,
    select,
    true,
    type_coerce,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as upsert
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql import ColumnElement

from horizon.core.http.pagination import PageParams, paginate, query_digest
from horizon.core.ids import uuid7
from horizon.modules.planning.domain.demand_types import DemandType
from horizon.modules.planning.domain.edits import ZERO, Basis, Change, Edit, EditStatus, Operation, Progress, Rule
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
    Column("carried_from", Integer),
    Column("rule", Text),
    Column("reference_periods", Integer),
    Column("basis", Text),
    Column("shares", ARRAY(Float)),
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
        Operation(row["operation"]),
        row["value"],
        scope,
        row["first_period"],
        row["last_period"],
        demand_type,
        None if row["rule"] is None else Rule(row["rule"]),
        row["reference_periods"],
    )
    kept = ("id", "plan_version_id", "seq", "base_seq", "reason", "created_by", "created_at")
    ended = ("series", "delta", "error_code", "ended_at", "undoes", "carried_from")
    return Edit(
        change=change,
        status=EditStatus(row["status"]),
        basis=None if row["basis"] is None else Basis(row["basis"]),
        shares=None if row["shares"] is None else tuple(row["shares"]),
        **{name: row[name] for name in (*kept, *ended)},
    )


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
    values = _asked(change) | {
        "id": id_,
        "plan_version_id": plan_version_id,
        "seq": seq,
        "base_seq": base_seq,
        "reason": reason,
        "created_by": by,
        "undoes": undoes,
    }
    await connection.execute(insert(adjustments).values(tenant_id=tenant_id, **values))
    row = (await connection.execute(select(adjustments).where(adjustments.c.id == id_))).mappings().one()
    return _edit(row)


def _asked(change: Change) -> dict[str, Any]:
    scope: list[Mapping[str, Any]] = [
        {"hierarchy": one.at.hierarchy.value, "level": one.at.level, "codes": list(one.codes)} for one in change.scope
    ]
    return {
        "operation": change.operation.value,
        "value": change.value,
        "scope": scope,
        "first_period": change.first,
        "last_period": change.last,
        "demand_type": change.demand_type,
        "rule": change.rule,
        "reference_periods": change.reference_periods,
    }


async def carry_edits(
    connection: AsyncConnection, tenant_id: UUID, plan_version_id: UUID, edits: Sequence[Edit]
) -> None:
    """The first edits of a new version: these of the one it was made from, in their order, one row each, which the
    trigger that keeps the log without gaps needs. An unlock names its lock by the place that it has here."""
    here = {edit.seq: seq for seq, edit in enumerate(edits, start=1)}
    rows = [
        _asked(edit.change)
        | {
            "tenant_id": tenant_id,
            "id": uuid7(),
            "plan_version_id": plan_version_id,
            "seq": seq,
            "base_seq": seq - 1,
            "reason": edit.reason,
            "created_by": edit.created_by,
            "carried_from": edit.seq,
            "undoes": None if edit.undoes is None else here[edit.undoes],
        }
        for seq, edit in enumerate(edits, start=1)
    ]
    if rows:
        await connection.execute(insert(adjustments), rows)


async def oldest_pending(connection: AsyncConnection, plan_version_id: UUID) -> timedelta | None:
    """How long the version's oldest pending edit has waited, by the database's clock; None when there is none."""
    query = select(type_coerce(func.now() - func.min(adjustments.c.created_at), Interval)).where(
        adjustments.c.plan_version_id == plan_version_id, _PENDING
    )
    age: timedelta | None = (await connection.execute(query)).scalar()
    return age


async def carried_pending(connection: AsyncConnection, plan_version_id: UUID) -> bool:
    query = select(adjustments.c.id).where(
        adjustments.c.plan_version_id == plan_version_id, _PENDING, adjustments.c.carried_from.is_not(None)
    )
    return (await connection.execute(query.limit(1))).first() is not None


async def read_carried(
    connection: AsyncConnection, plan_version_id: UUID, based_on: UUID, threshold: float, page: PageParams
) -> tuple[list[tuple[Edit, float]], str | None]:
    """One page of the edits that came from `based_on` and failed, were shared by something else than there, or add an
    amount that differs from the one there by more than `threshold` of it; each with that one. In order."""
    earlier = adjustments.alias("earlier")
    before = func.abs(earlier.c.delta)
    # What is left of a sum of floats is no change.
    allowed = threshold * before + ZERO * func.greatest(1, before, func.abs(adjustments.c.value))
    query = (
        select(adjustments, earlier.c.delta.label("delta_before"))
        .join(
            earlier,
            and_(
                earlier.c.tenant_id == adjustments.c.tenant_id,
                earlier.c.plan_version_id == based_on,
                earlier.c.seq == adjustments.c.carried_from,
            ),
        )
        .where(
            adjustments.c.plan_version_id == plan_version_id,
            or_(
                adjustments.c.status == EditStatus.FAILED.value,
                func.abs(adjustments.c.delta - earlier.c.delta) > allowed,
                adjustments.c.basis != earlier.c.basis,  # null, so not true, for an edit without a rule
            ),
        )
    )
    digest = query_digest("planning.carried-adjustments", str(plan_version_id), repr(threshold))
    rows, cursor = await paginate(connection, query, [adjustments.c.seq], page, query_id=digest)
    return [(_edit(row._mapping), row.delta_before) for row in rows], cursor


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


def _in_force(plan_version_id: UUID, up_to: int | None) -> ColumnElement[bool]:
    """Of the events of a version, up to `up_to` or all: the locks that none of them took away."""
    unlocks = adjustments.alias("unlocks")
    removed = select(unlocks.c.undoes).where(
        unlocks.c.plan_version_id == plan_version_id,
        unlocks.c.operation == Operation.UNLOCK.value,
        true() if up_to is None else unlocks.c.seq <= up_to,
    )
    return and_(
        adjustments.c.plan_version_id == plan_version_id,
        adjustments.c.operation == Operation.LOCK.value,
        adjustments.c.status != EditStatus.FAILED.value,
        true() if up_to is None else adjustments.c.seq <= up_to,
        adjustments.c.seq.not_in(removed),
    )


async def locks_in_force(
    connection: AsyncConnection,
    plan_version_id: UUID,
    up_to: int | None = None,
    first: date = date.min,
    last: date = date.max,
) -> list[Edit]:
    """The version's locks that are in force after its event `up_to`, or now, and hold something in the periods from
    `first` to `last`, in order. There are at most `domain.locks.MAX_LOCKS`."""
    query = select(adjustments).where(
        _in_force(plan_version_id, up_to), adjustments.c.first_period <= last, adjustments.c.last_period >= first
    )
    return [_edit(row) for row in (await connection.execute(query.order_by(adjustments.c.seq))).mappings()]


async def read_locks(
    connection: AsyncConnection, plan_version_id: UUID, page: PageParams
) -> tuple[list[Edit], str | None]:
    """One page of the version's locks in force, the newest first."""
    rows, cursor = await paginate(
        connection,
        select(adjustments).where(_in_force(plan_version_id, None)),
        [adjustments.c.seq],
        page,
        query_id=query_digest("planning.locks", str(plan_version_id)),
        descending=True,
    )
    return [_edit(row._mapping) for row in rows], cursor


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


async def recorded_folds(connection: AsyncConnection, plan_version_id: UUID) -> list[tuple[int, int]]:
    """The `seq` of each fold of the version and how many series it has, in order."""
    query = select(folds.c.seq, folds.c.series).where(folds.c.plan_version_id == plan_version_id)
    return [(row.seq, row.series) for row in await connection.execute(query.order_by(folds.c.seq))]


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


async def keep_shares(
    connection: AsyncConnection, edit_id: UUID, basis: Basis, shares: Sequence[float]
) -> tuple[Basis, tuple[float, ...]]:
    """Keep what an edit is shared by before its first row is written, once: those that count are the answer. The last
    bits of a sum are not the same each time, and every attempt has to write the same rows."""
    await connection.execute(
        update(adjustments)
        .where(adjustments.c.id == edit_id, _PENDING, adjustments.c.basis.is_(None))
        .values(basis=basis.value, shares=list(shares))
    )
    query = select(adjustments.c.basis, adjustments.c.shares).where(adjustments.c.id == edit_id)
    row = (await connection.execute(query)).one()
    if row.basis is None:  # another attempt ended it as failed
        return basis, tuple(shares)
    return Basis(row.basis), tuple(row.shares)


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
