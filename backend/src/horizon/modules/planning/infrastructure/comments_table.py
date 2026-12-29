"""`planning.comments` and `planning.comment_mentions` (migration 6b9e2d4f7a18). Every function runs inside a tenant
transaction, and names the plan version of what it reads."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy import (
    Column,
    Date,
    DateTime,
    MetaData,
    Row,
    Select,
    SmallInteger,
    Table,
    Text,
    Uuid,
    and_,
    delete,
    func,
    insert,
    or_,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql import ColumnElement

from horizon.core.http.pagination import PageParams, paginate, query_digest
from horizon.modules.planning.domain.comments import Cell, Comment
from horizon.modules.planning.domain.demand_types import DemandType
from horizon.modules.planning.domain.grid import Filter, Hierarchy, Level

_metadata = MetaData(schema="planning")
comments = Table(
    "comments",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("plan_version_id", Uuid, nullable=False),
    Column("root_id", Uuid),
    Column("adjustment_id", Uuid),
    Column("scope", JSONB(none_as_null=True)),
    Column("scope_key", Text),
    Column("first_period", Date),
    Column("last_period", Date),
    Column("demand_type", Text),
    Column("body", Text),
    Column("created_by", Text, nullable=False),
    Column("created_at", DateTime(timezone=True)),
    Column("deleted_at", DateTime(timezone=True)),
)
mentions = Table(
    "comment_mentions",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("comment_id", Uuid, primary_key=True),
    Column("place", SmallInteger, primary_key=True),
    Column("user_id", Text, nullable=False),
)
_replies = comments.alias("replies")
_LEFT = (
    select(func.count())
    .where(
        _replies.c.tenant_id == comments.c.tenant_id,
        _replies.c.plan_version_id == comments.c.plan_version_id,
        _replies.c.root_id == comments.c.id,
        _replies.c.deleted_at.is_(None),
    )
    .scalar_subquery()
)
# A comment that was deleted stays while something replies to it.
_SHOWN = or_(comments.c.deleted_at.is_(None), and_(comments.c.root_id.is_(None), _LEFT > 0))


def _filters(scope: Iterable[Mapping[str, Any]]) -> tuple[Filter, ...]:
    return tuple(Filter(Level(Hierarchy(one["hierarchy"]), one["level"]), tuple(one["codes"])) for one in scope)


def _comment(row: Row[tuple[object, ...]], named: Mapping[UUID, Mapping[int, str]]) -> Comment:
    found = row._mapping
    cell = None
    if found["scope_key"] is not None:
        cell = Cell(
            _filters(found["scope"]),
            found["first_period"],
            found["last_period"],
            None if found["demand_type"] is None else DemandType(found["demand_type"]),
        )
    kept = ("id", "plan_version_id", "root_id", "adjustment_id", "body", "created_by", "created_at", "deleted_at")
    values = {name: found[name] for name in kept}
    return Comment(cell=cell, replies=found["replies"], mentions=named.get(found["id"], {}), **values)


def _read(plan_version_id: UUID) -> Select[tuple[object, ...]]:
    return select(comments, _LEFT.label("replies")).where(comments.c.plan_version_id == plan_version_id, _SHOWN)


@dataclass(frozen=True, slots=True)
class Place:
    """What a comment is on: cells, an edit, or what its thread is on."""

    root_id: UUID | None
    adjustment_id: UUID | None
    scope: tuple[Filter, ...] | None


async def read_place(connection: AsyncConnection, plan_version_id: UUID, comment_id: UUID) -> Place | None:
    """Also of a deleted one, whose replies are still there."""
    query = select(comments.c.root_id, comments.c.adjustment_id, comments.c.scope)
    query = query.where(comments.c.plan_version_id == plan_version_id, comments.c.id == comment_id)
    row = (await connection.execute(query)).one_or_none()
    if row is None:
        return None
    return Place(row.root_id, row.adjustment_id, None if row.scope is None else _filters(row.scope))


async def _mentions(connection: AsyncConnection, ids: Sequence[UUID]) -> dict[UUID, dict[int, str]]:
    found: dict[UUID, dict[int, str]] = defaultdict(dict)
    if ids:
        query = select(mentions.c.comment_id, mentions.c.place, mentions.c.user_id)
        for row in await connection.execute(query.where(mentions.c.comment_id.in_(ids))):
            found[row.comment_id][row.place] = row.user_id
    return found


async def get_comment(connection: AsyncConnection, plan_version_id: UUID, comment_id: UUID) -> Comment | None:
    row = (await connection.execute(_read(plan_version_id).where(comments.c.id == comment_id))).one_or_none()
    return None if row is None else _comment(row, await _mentions(connection, [comment_id]))


async def count(connection: AsyncConnection, plan_version_id: UUID, root_id: UUID | None = None) -> int:
    """The version's comments, or the replies to one, with those that were deleted."""
    query = select(func.count()).select_from(comments).where(comments.c.plan_version_id == plan_version_id)
    if root_id is not None:
        query = query.where(comments.c.root_id == root_id)
    return int((await connection.execute(query)).scalar_one())


async def add(
    connection: AsyncConnection,
    tenant_id: UUID,
    comment_id: UUID,
    plan_version_id: UUID,
    body: str,
    by: str,
    named: Sequence[str],
    *,
    root_id: UUID | None = None,
    adjustment_id: UUID | None = None,
    cell: Cell | None = None,
) -> None:
    place: dict[str, object] = {}
    if cell is not None:
        place = {
            "scope": [
                {"hierarchy": one.at.hierarchy.value, "level": one.at.level, "codes": list(one.codes)}
                for one in cell.scope
            ],
            "scope_key": cell.key,
            "first_period": cell.first,
            "last_period": cell.last,
            "demand_type": cell.demand_type,
        }
    await connection.execute(
        insert(comments).values(
            tenant_id=tenant_id,
            id=comment_id,
            plan_version_id=plan_version_id,
            root_id=root_id,
            adjustment_id=adjustment_id,
            body=body,
            created_by=by,
            **place,
        )
    )
    if named:
        rows = [
            {"tenant_id": tenant_id, "comment_id": comment_id, "place": place, "user_id": user_id}
            for place, user_id in enumerate(named, start=1)
        ]
        await connection.execute(insert(mentions), rows)


async def remove(connection: AsyncConnection, comment_id: UUID) -> bool:
    """Forget what the comment says and whom it names; False when that was done before."""
    done = await connection.execute(
        update(comments)
        .where(comments.c.id == comment_id, comments.c.deleted_at.is_(None))
        .values(body=None, deleted_at=func.now())
    )
    await connection.execute(delete(mentions).where(mentions.c.comment_id == comment_id))
    return done.rowcount == 1


async def _page(
    connection: AsyncConnection,
    query: Select[tuple[object, ...]],
    page: PageParams,
    digest: str,
    *,
    descending: bool,
) -> tuple[list[Comment], str | None]:
    rows, cursor = await paginate(connection, query, [comments.c.id], page, query_id=digest, descending=descending)
    named = await _mentions(connection, [row.id for row in rows])
    return [_comment(row, named) for row in rows], cursor


async def read_threads(
    connection: AsyncConnection,
    plan_version_id: UUID,
    page: PageParams,
    *,
    adjustment_id: UUID | None = None,
    cell: Cell | None = None,
) -> tuple[list[Comment], str | None]:
    """One page of the version's comments that reply to none, the newest first: all, those on an event of the log, or
    those on these cells in periods that meet the cell's."""
    where: list[ColumnElement[bool]] = [comments.c.root_id.is_(None)]
    if adjustment_id is not None:
        where.append(comments.c.adjustment_id == adjustment_id)
    if cell is not None:
        where += [
            comments.c.scope_key == cell.key,
            comments.c.first_period <= cell.last,
            comments.c.last_period >= cell.first,
        ]
    digest = query_digest("planning.comments", str(plan_version_id), str(adjustment_id), repr(cell))
    return await _page(connection, _read(plan_version_id).where(*where), page, digest, descending=True)


async def read_replies(
    connection: AsyncConnection, plan_version_id: UUID, root_id: UUID, page: PageParams
) -> tuple[list[Comment], str | None]:
    """One page of the replies to a comment, the oldest first."""
    digest = query_digest("planning.comment-replies", str(plan_version_id), str(root_id))
    query = _read(plan_version_id).where(comments.c.root_id == root_id)
    return await _page(connection, query, page, digest, descending=False)


async def count_on_cells(
    connection: AsyncConnection, plan_version_id: UUID, keys: Sequence[str], first: date, last: date
) -> list[tuple[str, date, date, int]]:
    """How many comments, without their replies, are on each of these cells, by the periods that they are on."""
    of = (comments.c.scope_key, comments.c.first_period, comments.c.last_period)
    query = (
        select(*of, func.count().label("n"))
        .where(
            comments.c.plan_version_id == plan_version_id,
            comments.c.scope_key.in_(keys),
            comments.c.first_period <= last,
            comments.c.last_period >= first,
            _SHOWN,
        )
        .group_by(*of)
    )
    return [(row.scope_key, row.first_period, row.last_period, row.n) for row in await connection.execute(query)]


@dataclass(frozen=True, slots=True)
class Written:
    """A comment as the worker reads it, without its text."""

    plan_version_id: UUID
    author: str
    mentioned: list[str]
    thread: list[str]  # who wrote the comment that it replies to, and the replies before it
    adjustment_id: UUID | None  # the event that it, or the comment it replies to, is on


async def read_written(connection: AsyncConnection, comment_id: UUID) -> Written | None:
    """None once the comment was deleted. It names the columns that `worker_rt` may read."""
    columns = (comments.c.plan_version_id, comments.c.root_id, comments.c.adjustment_id, comments.c.created_by)
    query = select(*columns).where(comments.c.id == comment_id, comments.c.deleted_at.is_(None))
    comment = (await connection.execute(query)).one_or_none()
    if comment is None:
        return None
    named = select(mentions.c.user_id).where(mentions.c.comment_id == comment_id).order_by(mentions.c.place)
    mentioned = list((await connection.execute(named)).scalars())
    adjustment_id, thread = comment.adjustment_id, list[str]()
    if comment.root_id is not None:
        others = select(comments.c.created_by, comments.c.adjustment_id, comments.c.deleted_at).where(
            comments.c.plan_version_id == comment.plan_version_id,
            or_(comments.c.id == comment.root_id, comments.c.root_id == comment.root_id),
            comments.c.id < comment_id,  # in the order of time: a later one is told of on its own
        )
        for row in await connection.execute(others.order_by(comments.c.id)):
            adjustment_id = adjustment_id or row.adjustment_id  # also of a first comment that was deleted
            if row.deleted_at is None:
                thread.append(row.created_by)
    return Written(comment.plan_version_id, comment.created_by, mentioned, thread, adjustment_id)
