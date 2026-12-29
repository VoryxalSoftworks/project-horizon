"""Comments on a plan version (issue #108, 05-planning-engine §5.7): written, read, deleted, and whom to tell.

The text of a comment is what a person wrote: it is in no log, event, audit detail or notice, which have ids only."""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.data_scope import current_scope
from horizon.core.http.errors import Forbidden
from horizon.core.http.pagination import PageParams
from horizon.core.ids import uuid7
from horizon.core.outbox import write_event
from horizon.core.permissions import Permission
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.catalog.api import read_hierarchy_level_counts_in
from horizon.modules.planning.application.inside import check_inside, hierarchies_of, only_inside
from horizon.modules.planning.application.overlaps import lines_above
from horizon.modules.planning.domain.comments import (
    MAX_COMMENTS,
    MAX_REPLIES,
    Cell,
    Comment,
    check_text,
    key_of,
    plain,
)
from horizon.modules.planning.domain.demand_types import DemandType, demand_type_of
from horizon.modules.planning.domain.edits import span
from horizon.modules.planning.domain.errors import (
    AdjustmentNotFound,
    CommentNotFound,
    GridNotReady,
    InvalidAdjustment,
    InvalidComment,
    PlanVersionNotFound,
    TooManyComments,
    UnknownMention,
)
from horizon.modules.planning.domain.grid import Filter, GridQuery, Hierarchy, Level, columns, step
from horizon.modules.planning.domain.scopes import covers
from horizon.modules.planning.domain.versions import PlanVersion
from horizon.modules.planning.infrastructure import (
    adjustments_table,
    comments_table,
    grid_loads_table,
    versions_table,
)
from horizon.modules.tenancy import api as tenancy

COMMENT = "plan_comment"  # the audit target type
ADDED_TOPIC = "planning.comment_added"
_EVENTS = uuid.UUID("a4d1b0c6-2f57-4f0e-8a39-5b7f0e6c9d21")  # namespace of the ids of the comments' events
_ITEMS = Level(Hierarchy.PRODUCT, 1)
FOUND = 10  # people that a search answers


@dataclass(frozen=True, slots=True)
class CellAsked:
    """Cells, in the terms of the grid."""

    scope: tuple[Filter, ...]
    first: date | None  # None: from the plan's first period, or to its last
    last: date | None
    demand_type: DemandType | None


@dataclass(frozen=True, slots=True)
class Place:
    """What a comment is on: one of these."""

    cell: CellAsked | None = None
    adjustment_id: UUID | None = None
    reply_to: UUID | None = None

    def __post_init__(self) -> None:
        if sum(one is not None for one in (self.cell, self.adjustment_id, self.reply_to)) != 1:
            raise InvalidComment("a comment is on a cell, on an edit, or replies to a comment: one of them")


@dataclass(frozen=True, slots=True)
class Told:
    """Whom the event of a comment tells."""

    plan_version_id: UUID
    scope: str  # the plan version's
    mentioned: tuple[str, ...]
    others: tuple[str, ...]  # who wrote in the same thread, or made the edit that it is on


async def add_comment_in(
    connection: AsyncConnection,
    context: TenantContext,
    version_id: UUID,
    place: Place,
    text: str,
    mentions: Sequence[str],
    *,
    actor: Actor,
) -> UUID:
    """Write a comment, its event for those it tells, and its audit event, in the caller's transaction; its id. In any
    state of the plan: it changes no number. Raises InvalidComment, UnknownMention, TooManyComments,
    PlanVersionNotFound, AdjustmentNotFound, CommentNotFound, OutsideDataScope, or what `_cell` raises."""
    text = check_text(text, mentions)
    await versions_table.lock_version(connection, version_id)  # so that two comments cannot both be the last allowed
    version = await _version(connection, version_id)
    if await comments_table.count(connection, version_id) >= MAX_COMMENTS:
        raise TooManyComments(f"a plan version has at most {MAX_COMMENTS} comments")
    cell = None
    about: Sequence[Filter] = ()
    if place.cell is not None:
        cell = await _cell(connection, version, place.cell)
        about = cell.scope
    elif place.adjustment_id is not None:
        edit = await adjustments_table.get_edit(connection, version_id, id_=place.adjustment_id)
        if edit is None:
            raise AdjustmentNotFound("the plan version has no such edit")
        about = edit.change.scope
    elif place.reply_to is not None:
        root = await comments_table.get_comment(connection, version_id, place.reply_to)
        if root is None or root.deleted_at is not None:
            raise CommentNotFound("the plan version has no such comment")
        if root.root_id is not None:
            raise InvalidComment("a reply has no replies: reply to the comment that it is under")
        if await comments_table.count(connection, version_id, root.id) >= MAX_REPLIES:
            raise TooManyComments(f"a comment has at most {MAX_REPLIES} replies")
        about = await _Places(connection, version_id).of(root)
    made_with = await versions_table.hierarchy_version_ids(connection, version_id)
    hierarchies = {Hierarchy(name): id_ for name, id_ in made_with.items()}
    await check_inside(connection, hierarchies, about)
    colleagues = await tenancy.read_colleagues(connection, mentions)
    if not all(name in colleagues and tenancy.can(colleagues[name], Permission.DATA_READ) for name in mentions):
        raise UnknownMention("somebody mentioned is no active member of the tenant who may see the plan")
    scopes = await tenancy.scopes_of(connection, mentions)
    if scopes:
        lines = await lines_above(connection, hierarchies, [about])
        if not all(covers(scope, about, lines) for scope in scopes.values()):
            raise UnknownMention("somebody mentioned does not see what this comment is on")
    comment_id = uuid7()
    await comments_table.add(
        connection,
        context.tenant_id,
        comment_id,
        version_id,
        text,
        actor.id,
        mentions,
        root_id=place.reply_to,
        adjustment_id=place.adjustment_id,
        cell=cell,
    )
    payload = {"comment_id": str(comment_id), "plan_version_id": str(version_id)}
    await write_event(connection, context, uuid.uuid5(_EVENTS, str(comment_id)), ADDED_TOPIC, payload)
    on = "cell" if cell is not None else "adjustment" if place.adjustment_id is not None else "reply"
    await _record(connection, context, version, comment_id, actor, "added", {"on": on, "mentions": len(mentions)})
    return comment_id


async def delete_comment(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    version_id: UUID,
    comment_id: UUID,
    *,
    actor: Actor,
    any_author: bool,
) -> None:
    """Forget the text of a comment and whom it names: its author's, or with `any_author` anybody's. Raises Forbidden,
    PlanVersionNotFound, or CommentNotFound, also for one that was deleted before."""
    async with unit_of_work.transaction(context) as connection:
        version = await _version(connection, version_id)
        comment = await comments_table.get_comment(connection, version_id, comment_id)
        if comment is None or comment.deleted_at is not None:
            raise CommentNotFound("the plan version has no such comment")
        await _check_seen(connection, version_id, comment)
        if comment.created_by != actor.id and not any_author:
            raise Forbidden("a comment is deleted by its author, or by a tenant admin")
        if not await comments_table.remove(connection, comment_id):
            raise CommentNotFound("the plan version has no such comment")
        own = comment.created_by == actor.id
        await _record(connection, context, version, comment_id, actor, "deleted", {"by": "author" if own else "admin"})


async def list_threads(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    version_id: UUID,
    page: PageParams,
    *,
    cell: CellAsked | None = None,
    adjustment_id: UUID | None = None,
) -> tuple[list[Comment], str | None, dict[str, tenancy.Member]]:
    """One page of the comments that reply to none, the newest first, and the members among those they name. For a
    limited caller, without those on anything outside their data scope: their text may say what is there."""
    async with unit_of_work.transaction(context) as connection:
        version = await _version(connection, version_id)
        on = None if cell is None else await _cell(connection, version, cell)
        found, cursor = await comments_table.read_threads(
            connection, version_id, page, adjustment_id=adjustment_id, cell=on
        )
        found = await _seen(connection, version_id, found)
        return found, cursor, await _people(connection, found)


async def read_comment(
    unit_of_work: UnitOfWork, context: TenantContext, version_id: UUID, comment_id: UUID
) -> tuple[Comment, dict[str, tenancy.Member]]:
    """One comment or reply, and the members it names. Raises CommentNotFound, also for one that was deleted, unless
    something replies to it."""
    async with unit_of_work.transaction(context) as connection:
        await _version(connection, version_id)
        comment = await comments_table.get_comment(connection, version_id, comment_id)
        if comment is None:
            raise CommentNotFound("the plan version has no such comment")
        await _check_seen(connection, version_id, comment)
        return comment, await _people(connection, [comment])


async def list_replies(
    unit_of_work: UnitOfWork, context: TenantContext, version_id: UUID, comment_id: UUID, page: PageParams
) -> tuple[list[Comment], str | None, dict[str, tenancy.Member]]:
    """One page of the replies to a comment, the oldest first."""
    async with unit_of_work.transaction(context) as connection:
        await _version(connection, version_id)
        comment = await comments_table.get_comment(connection, version_id, comment_id)
        if comment is None:
            raise CommentNotFound("the plan version has no such comment")
        await _check_seen(connection, version_id, comment)
        found, cursor = await comments_table.read_replies(connection, version_id, comment_id, page)
        return found, cursor, await _people(connection, found)


async def find_people(
    unit_of_work: UnitOfWork, context: TenantContext, version_id: UUID, start: str, *, may_approve: bool = False
) -> list[tenancy.Member]:
    """Whom a comment on the plan version may mention, by the start of their address: the first `FOUND`. With
    `may_approve`, whom its demand review may have as owners: nobody with a data scope, who would sign off numbers that
    they do not see."""
    permission = Permission.STAGES_APPROVE if may_approve else Permission.DATA_READ
    async with unit_of_work.transaction(context) as connection:
        await _version(connection, version_id)
        found = await tenancy.find_colleagues(connection, start, permission, limit=FOUND)
        limited = await tenancy.scopes_of(connection, [one.user_id for one in found]) if may_approve else {}
        return [one for one in found if one.user_id not in limited]


async def count_on_grid(
    unit_of_work: UnitOfWork, context: TenantContext, version_id: UUID, query: GridQuery, codes: Sequence[str]
) -> tuple[tuple[date, ...], dict[str, list[int]]]:
    """The columns of a grid's query, and how many comments are on the cells of its rows with these codes, by column:
    those rows only that have one."""
    async with unit_of_work.transaction(context) as connection:
        version = await _version(connection, version_id)
        run, hierarchies = await _made_of(connection, version, query)
        shown = columns(query, run.first, run.periods, run.bucket)
        if not shown.length:
            return shown.starts, {}
        demand_type = _type(run, query.demand_type)
        scopes = [(*query.conditions, Filter(query.shown, (code,))) for code in dict.fromkeys(codes)]
        scopes = await only_inside(connection, hierarchies, scopes, lambda one: one)
        lines = await lines_above(connection, hierarchies, scopes)
        rows = {key_of(plain(scope, lines), demand_type): scope[-1].codes[0] for scope in scopes}
        starts = [step(run.first, shown.skipped + place, run.bucket) for place in range(shown.length)]
        found = await comments_table.count_on_cells(connection, version_id, list(rows), starts[0], starts[-1])
    counts: dict[str, list[int]] = {}
    for key, first, last, count in found:
        row = counts.setdefault(rows[key], [0] * len(shown.parts))
        for column, places in enumerate(shown.parts):
            if any(first <= starts[place] <= last for place in places):
                row[column] += count
    return shown.starts, counts


async def told_of(connection: AsyncConnection, comment_id: UUID) -> Told | None:
    """Whom a comment tells, for the worker: each person once, a mention first, and never its author. Only those who
    are still members that may see the plan: a comment keeps the id of an author whose account was deleted. None when
    it was deleted meanwhile, or its plan version was."""
    found = await comments_table.read_written(connection, comment_id)
    version = None if found is None else await versions_table.get_version(connection, found.plan_version_id)
    if found is None or version is None:
        return None
    others = found.thread
    if found.adjustment_id is not None:
        edit = await adjustments_table.get_edit(connection, version.id, id_=found.adjustment_id)
        others = others if edit is None else [*others, edit.created_by]
    see = await tenancy.who_can(connection, {*found.mentioned, *others} - {found.author}, Permission.DATA_READ)
    see -= await _not_seeing(connection, version.id, comment_id, see)
    named = tuple(dict.fromkeys(one for one in found.mentioned if one in see))
    rest = tuple(dict.fromkeys(one for one in others if one in see and one not in named))
    return Told(version.id, version.scope, named, rest)


async def _not_seeing(
    connection: AsyncConnection, version_id: UUID, comment_id: UUID, users: Collection[str]
) -> frozenset[str]:
    # Those of these users whose data scope does not have what the comment is on: they could not open it.
    scopes = await tenancy.scopes_of(connection, users)
    if not scopes:
        return frozenset()
    about = await _Places(connection, version_id).of_id(comment_id)
    made_with = await versions_table.hierarchy_version_ids(connection, version_id)
    lines = await lines_above(connection, {Hierarchy(name): id_ for name, id_ in made_with.items()}, [about])
    return frozenset(user for user, scope in scopes.items() if not covers(scope, about, lines))


class _Places:
    """What comments are on, as the filters of the cells or of the edit; a reply is where its thread is."""

    def __init__(self, connection: AsyncConnection, version_id: UUID) -> None:
        self._connection, self._version_id = connection, version_id

    async def of(self, comment: Comment) -> Sequence[Filter]:
        """None at all, the whole plan, when it cannot be told: nobody with a data scope sees that."""
        if comment.root_id is not None:
            return await self.of_id(comment.root_id)
        return comment.cell.scope if comment.cell is not None else await self._of_edit(comment.adjustment_id)

    async def of_id(self, comment_id: UUID) -> Sequence[Filter]:
        """The same without its text, which the worker may not read."""
        about = await comments_table.read_place(self._connection, self._version_id, comment_id)
        if about is not None and about.root_id is not None:
            about = await comments_table.read_place(self._connection, self._version_id, about.root_id)
        if about is None:
            return ()
        return about.scope if about.scope is not None else await self._of_edit(about.adjustment_id)

    async def _of_edit(self, adjustment_id: UUID | None) -> Sequence[Filter]:
        if adjustment_id is None:
            return ()
        edit = await adjustments_table.get_edit(self._connection, self._version_id, id_=adjustment_id)
        return () if edit is None else edit.change.scope


async def _seen(connection: AsyncConnection, version_id: UUID, found: list[Comment]) -> list[Comment]:
    """Those that the caller sees."""
    if current_scope() is None:
        return found
    on = _Places(connection, version_id)
    about = [(comment, await on.of(comment)) for comment in found]
    own = await only_inside(connection, await hierarchies_of(connection, version_id), about, lambda one: one[1])
    return [comment for comment, _ in own]


async def _check_seen(connection: AsyncConnection, version_id: UUID, comment: Comment) -> None:
    if not await _seen(connection, version_id, [comment]):
        raise CommentNotFound("the plan version has no such comment")


async def _version(connection: AsyncConnection, version_id: UUID) -> PlanVersion:
    version = await versions_table.get_version(connection, version_id)
    if version is None:
        raise PlanVersionNotFound("no such plan version")
    return version


async def _made_of(
    connection: AsyncConnection, version: PlanVersion, query: GridQuery | None, scope: Sequence[Filter] = ()
) -> tuple[grid_loads_table.RunPeriods, dict[Hierarchy, UUID]]:
    """The run and the hierarchies of the version, which have the levels asked for. Raises GridNotReady or
    InvalidGridQuery."""
    run = await grid_loads_table.get_run_periods(connection, version.run_id)
    if run is None:
        raise GridNotReady("the plan version is not loaded yet: open its grid first", retry_after=3)
    made_with = await versions_table.hierarchy_version_ids(connection, version.id)
    hierarchies = {Hierarchy(name): id_ for name, id_ in made_with.items()}
    counts = await read_hierarchy_level_counts_in(connection, hierarchies.values())
    asked = query or GridQuery((_ITEMS,), (), tuple(scope), None, None, None)
    asked.check_levels({name: counts[id_] for name, id_ in hierarchies.items()})
    return run, hierarchies


async def _cell(connection: AsyncConnection, version: PlanVersion, asked: CellAsked) -> Cell:
    """The cells, said in the one way. Raises GridNotReady, InvalidGridQuery, DemandTypeRequired or InvalidComment."""
    run, hierarchies = await _made_of(connection, version, None, asked.scope)
    try:
        places = span(asked.first, asked.last, run.first, run.periods, run.bucket)
    except InvalidAdjustment:
        raise InvalidComment("no period of the plan starts in these days") from None
    first, last = (step(run.first, place, run.bucket) for place in (places.skipped, places.skipped + places.length - 1))
    scope = plain(asked.scope, await lines_above(connection, hierarchies, [asked.scope]))
    return Cell(scope, first, last, _type(run, asked.demand_type))


def _type(run: grid_loads_table.RunPeriods, asked: DemandType | None) -> DemandType | None:
    """None for a plan with one type at most, as in its edits."""
    found = demand_type_of(run.demand_types, asked)
    return found if len(run.demand_types) > 1 else None


async def _people(connection: AsyncConnection, found: Sequence[Comment]) -> dict[str, tenancy.Member]:
    named = {user_id for one in found for user_id in (one.created_by, *(one.mentions or {}).values())}
    return await tenancy.read_colleagues(connection, named)


async def _record(
    connection: AsyncConnection,
    context: TenantContext,
    version: PlanVersion,
    comment_id: UUID,
    actor: Actor,
    what: str,
    details: Mapping[str, str | int | None],
) -> None:
    """The audit event: never the text, nor whom it names."""
    about: dict[str, str | int | None] = {"scope": version.scope, "version": version.version, **details}
    target = (COMMENT, comment_id)
    await record(connection, context.tenant_id, actor, f"plan_comment.{what}", target=target, details=about)
