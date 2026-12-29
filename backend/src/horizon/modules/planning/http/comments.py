"""The routes of the comments on a plan version (issue #108, 05-planning-engine §5.7, 09-api-design §4). Keep handlers
thin. They are for people: an API key can use none of them."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Query
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from horizon.core.auditing import audited, not_audited
from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.data_scope import whole_tenant
from horizon.core.http.errors import Forbidden, InvalidCursor
from horizon.core.http.idempotency import IdempotentRequest, idempotency, not_idempotent
from horizon.core.http.identity import Identity
from horizon.core.http.pagination import CursorPage, PageParams, page_params
from horizon.core.http.permissions import require_permission
from horizon.core.http.resources import Database
from horizon.core.permissions import Permission
from horizon.modules.audit.api import Caller
from horizon.modules.planning.application import comments as service
from horizon.modules.planning.application.comments import CellAsked, Place
from horizon.modules.planning.domain.comments import MAX_LENGTH, MAX_MENTIONS, Comment
from horizon.modules.planning.domain.demand_types import DemandType
from horizon.modules.planning.domain.errors import (
    AdjustmentNotFound,
    CommentNotFound,
    DemandTypeRequired,
    GridNotReady,
    InvalidAdjustment,
    InvalidComment,
    InvalidGridQuery,
    PlanVersionNotFound,
    TooManyComments,
    UnknownMention,
)
from horizon.modules.planning.domain.grid import OUTSIDE
from horizon.modules.planning.http.edits import ScopeIn, ScopeOut
from horizon.modules.planning.http.grid import Code, GridRowsIn
from horizon.modules.tenancy import api as tenancy


@raises(Forbidden)
async def _person(identity: Identity) -> None:
    """Comments are words between people: an API key gets `403 forbidden`."""
    if identity.is_key:
        raise Forbidden("an API key neither reads nor writes comments")


router = api_router(tags=["planning"])
_READ = [Depends(require_permission(Permission.DATA_READ)), Depends(_person)]
_WRITE = [Depends(require_permission(Permission.COMMENTS_WRITE)), Depends(_person)]
_OF_A_CELL = (GridNotReady, InvalidGridQuery, DemandTypeRequired, InvalidAdjustment)
_KNOWN = "null for one who is no member of the tenant any more, or whose address only their identity provider has"


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CellIn(_Model):
    scope: list[ScopeIn] = Field(
        max_length=32,
        description="As of an edit: the levels and codes of the cell's row, and the grid's filters. Empty: the whole "
        "plan. The same series are the same cell, however the grid was opened to them",
    )
    first: date | None = Field(default=None, description="Only the plan's periods that start on this day or later")
    last: date | None = Field(default=None, description="Only the plan's periods that start on this day or before")
    demand_type: DemandType | None = Field(
        default=None, description="Needed when the plan's series are of several demand types"
    )

    def asked(self) -> CellAsked:
        return CellAsked(tuple(one.filter() for one in self.scope), self.first, self.last, self.demand_type)


class CommentIn(_Model):
    text: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_LENGTH, pattern=r"^[^\x00]*$")
    ] = Field(description="`@[1]` stands for the first person of `mentions`, `@[2]` for the second, and so on")
    mentions: list[Annotated[str, StringConstraints(min_length=1, max_length=64, pattern=r"^[^\x00]*$")]] = Field(
        default=[], max_length=MAX_MENTIONS, description="Their user ids (`people`), each one once and in the text"
    )
    cell: CellIn | None = Field(default=None, description="What it is on: this,")
    adjustment_id: UUID | None = Field(default=None, description="or this edit or lock,")
    reply_to: UUID | None = Field(default=None, description="or the comment that it replies to, which is no reply")

    def place(self) -> Place:
        return Place(None if self.cell is None else self.cell.asked(), self.adjustment_id, self.reply_to)


class CommentQueryIn(_Model):
    cell: CellIn | None = Field(default=None, description="Only those on this cell, in periods that meet its own")
    adjustment_id: UUID | None = Field(default=None, description="Only those on this edit or lock")
    limit: int = Field(default=50, ge=1, le=100)
    cursor: str | None = Field(default=None, max_length=2048, description="The `next_cursor` of the page before")


class GridCommentsIn(GridRowsIn):
    codes: list[Code | None] = Field(
        min_length=1, max_length=200, description="The rows to look at: the codes of a page of `grid:query`"
    )


class PersonOut(_Model):
    user_id: str
    email: str | None = Field(description=_KNOWN)

    @classmethod
    def of(cls, user_id: str, people: Mapping[str, tenancy.Member]) -> PersonOut:
        return cls(user_id=user_id, email=people[user_id].email if user_id in people else None)


class MentionOut(PersonOut):
    place: int = Field(description="`@[place]` in the text")


class CommentCellOut(_Model):
    scope: list[ScopeOut]
    first: date = Field(description="The start of its first period")
    last: date = Field(description="The start of its last period")
    demand_type: DemandType | None


class CommentOut(_Model):
    id: UUID
    text: str | None = Field(
        description="Plain text; null for a comment that was deleted, which is shown while something replies to it. A "
        "place `@[n]` that is not in `mentions` was of somebody whose account was deleted"
    )
    mentions: list[MentionOut]
    author: PersonOut
    created_at: datetime
    cell: CommentCellOut | None = Field(description="What it is on: this, an edit, or the comment it replies to")
    adjustment_id: UUID | None
    reply_to: UUID | None
    replies: int = Field(description="How many reply to it")

    @classmethod
    def of(cls, comment: Comment, people: Mapping[str, tenancy.Member]) -> CommentOut:
        cell = None
        if comment.cell is not None:
            scope = [
                ScopeOut(hierarchy=one.at.hierarchy, level=one.at.level, codes=[code or None for code in one.codes])
                for one in comment.cell.scope
            ]
            cell = CommentCellOut(
                scope=scope, first=comment.cell.first, last=comment.cell.last, demand_type=comment.cell.demand_type
            )
        return cls(
            id=comment.id,
            text=comment.body,
            mentions=[
                MentionOut(place=place, **PersonOut.of(user_id, people).model_dump())
                for place, user_id in sorted((comment.mentions or {}).items())
            ],
            author=PersonOut.of(comment.created_by, people),
            created_at=comment.created_at,
            cell=cell,
            adjustment_id=comment.adjustment_id,
            reply_to=comment.root_id,
            replies=comment.replies,
        )


class CreatedCommentOut(_Model):
    id: UUID


class CommentCountOut(_Model):
    code: str | None = Field(description="As in the grid: null for the series that are under no node")
    comments: list[int] = Field(description="By period: how many are on the cell, without their replies")


class GridCommentsOut(_Model):
    periods: list[date] = Field(description="As in the grid")
    rows: list[CommentCountOut] = Field(description="Those of `codes` with a comment")


class PeopleOut(_Model):
    items: list[PersonOut] = Field(description=f"The first {service.FOUND}, by address")


@router.post(
    "/plan-versions/{plan_version_id}/comments",
    status_code=201,
    response_model=CreatedCommentOut,
    dependencies=[*_WRITE, Depends(whole_tenant)],
)
@audited("plan_comment.added")
@raises(
    PlanVersionNotFound,
    AdjustmentNotFound,
    CommentNotFound,
    InvalidComment,
    UnknownMention,
    TooManyComments,
    *_OF_A_CELL,
)
async def create_plan_comment(
    plan_version_id: UUID,
    body: CommentIn,
    identity: Identity,
    actor: Caller,
    idempotent: Annotated[IdempotentRequest, Depends(idempotency)],
    database: Database,
) -> Response:
    """Comment on a cell of the plan, on an edit of it, or on a comment, in any state of the plan. It cannot be changed,
    only deleted. Those it mentions are told, and so are the others of its thread and whoever made the edit. Only
    active members of the tenant who may see the plan can be mentioned. A plan version has at most 10,000 comments, and
    a comment 200 replies: `409 too_many_comments`. Send an `Idempotency-Key`: the same request is then one comment."""
    async with database.transaction(identity.tenant) as connection:

        async def create() -> Response:
            made = await service.add_comment_in(
                connection, identity.tenant, plan_version_id, body.place(), body.text, body.mentions, actor=actor
            )
            # Without the text: the answer is kept for a day for a request that is repeated, also once it is deleted.
            return JSONResponse(CreatedCommentOut(id=made).model_dump(mode="json"), 201)

        return await idempotent.respond(connection, create)


@router.post(
    "/plan-versions/{plan_version_id}/comments:query",
    dependencies=[*_READ, Depends(not_idempotent("a read: it changes nothing")), Depends(whole_tenant)],
)
@not_audited("a read")
@raises(PlanVersionNotFound, InvalidComment, InvalidCursor, *_OF_A_CELL)
async def query_plan_comments(
    plan_version_id: UUID, body: CommentQueryIn, identity: Identity, database: Database
) -> CursorPage[CommentOut]:
    """The comments on the plan version, on a cell of it or on an edit, the newest first. Their replies are read one by
    one (`replies`)."""
    if body.cell is not None and body.adjustment_id is not None:
        raise InvalidComment("ask for a cell or for an edit, not for both")
    found, cursor, people = await service.list_threads(
        database,
        identity.tenant,
        plan_version_id,
        PageParams(body.limit, body.cursor),
        cell=None if body.cell is None else body.cell.asked(),
        adjustment_id=body.adjustment_id,
    )
    return CursorPage(items=[CommentOut.of(one, people) for one in found], next_cursor=cursor)


@router.get("/plan-versions/{plan_version_id}/comments/{comment_id}", dependencies=[*_READ, Depends(whole_tenant)])
@raises(PlanVersionNotFound, CommentNotFound)
async def get_plan_comment(
    plan_version_id: UUID, comment_id: UUID, identity: Identity, database: Database
) -> CommentOut:
    """One comment or reply, such as the one that a notice is about: what it is on, or the comment that it replies to
    (`reply_to`). `404 comment_not_found` once it was deleted, unless something replies to it."""
    comment, people = await service.read_comment(database, identity.tenant, plan_version_id, comment_id)
    return CommentOut.of(comment, people)


@router.get(
    "/plan-versions/{plan_version_id}/comments/{comment_id}/replies", dependencies=[*_READ, Depends(whole_tenant)]
)
@raises(PlanVersionNotFound, CommentNotFound)
async def list_plan_comment_replies(
    plan_version_id: UUID,
    comment_id: UUID,
    identity: Identity,
    database: Database,
    page: Annotated[PageParams, Depends(page_params)],
) -> CursorPage[CommentOut]:
    """The replies to a comment, the oldest first, without those that were deleted."""
    found, cursor, people = await service.list_replies(database, identity.tenant, plan_version_id, comment_id, page)
    return CursorPage(items=[CommentOut.of(one, people) for one in found], next_cursor=cursor)


@router.delete(
    "/plan-versions/{plan_version_id}/comments/{comment_id}",
    status_code=204,
    response_class=Response,
    dependencies=[*_READ, Depends(whole_tenant)],
)
@audited("plan_comment.deleted")
@raises(PlanVersionNotFound, CommentNotFound, Forbidden)
async def delete_plan_comment(
    plan_version_id: UUID, comment_id: UUID, identity: Identity, actor: Caller, database: Database
) -> Response:
    """Delete one's own comment, or as a tenant admin (`users.manage`) anybody's. Its text and its mentions are gone at
    once. While something replies to it, its place stays, without them."""
    any_author = Permission.USERS_MANAGE in identity.permissions
    await service.delete_comment(
        database, identity.tenant, plan_version_id, comment_id, actor=actor, any_author=any_author
    )
    return Response(status_code=204)


@router.post(
    "/plan-versions/{plan_version_id}/grid:comments",
    dependencies=[*_READ, Depends(not_idempotent("a read: it changes nothing")), Depends(whole_tenant)],
)
@not_audited("a read")
@raises(PlanVersionNotFound, InvalidComment, *_OF_A_CELL)
async def count_plan_grid_comments(
    plan_version_id: UUID, body: GridCommentsIn, identity: Identity, database: Database
) -> GridCommentsOut:
    """How many comments are on the cells of these rows of a `grid:query`, by period. Those on cells inside them, or
    around them, are not counted."""
    codes = [code or OUTSIDE for code in body.codes]
    periods, rows = await service.count_on_grid(database, identity.tenant, plan_version_id, body.query(), codes)
    return GridCommentsOut(
        periods=list(periods),
        rows=[CommentCountOut(code=code or None, comments=counts) for code, counts in rows.items()],
    )


@router.get("/plan-versions/{plan_version_id}/people", dependencies=[*_WRITE, Depends(whole_tenant)])
@raises(PlanVersionNotFound)
async def find_plan_people(
    plan_version_id: UUID,
    identity: Identity,
    database: Database,
    q: Annotated[
        str,
        Query(
            min_length=tenancy.MIN_SEARCH,
            max_length=100,
            pattern=r"^[^\x00]*$",
            description="How their e-mail address starts",
        ),
    ],
    may_approve: Annotated[
        bool, Query(description="Only those who may approve stages: the owners that a demand review can have")
    ] = False,
) -> PeopleOut:
    """The people whom a comment on the plan version may mention: active members of the tenant who may see it."""
    found = await service.find_people(database, identity.tenant, plan_version_id, q, may_approve=may_approve)
    return PeopleOut(items=[PersonOut(user_id=one.user_id, email=one.email) for one in found])
