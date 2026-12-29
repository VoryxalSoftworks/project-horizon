"""The routes of a plan version's edits (issues #431 and #31, 05-planning-engine §3 to §5, 09-api-design §4). Keep
handlers thin."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from horizon.core.auditing import audited, not_audited
from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.data_scope import whole_tenant
from horizon.core.http.errors import ServingBusy, WorkflowsUnavailable
from horizon.core.http.idempotency import IdempotentRequest, idempotency, not_idempotent
from horizon.core.http.identity import Identity
from horizon.core.http.pagination import CursorPage, PageParams, page_params
from horizon.core.http.permissions import require_permission
from horizon.core.http.problems import problem
from horizon.core.http.rate_limits import cost
from horizon.core.http.resources import Database, ServingStore, WorkflowsIfAny
from horizon.core.permissions import Permission
from horizon.modules.audit.api import Caller
from horizon.modules.planning.application import edits as service
from horizon.modules.planning.application.edits import Asked, Preview
from horizon.modules.planning.domain.demand_types import DemandType
from horizon.modules.planning.domain.edits import YEAR, Basis, Edit, EditStatus, Operation, Rule
from horizon.modules.planning.domain.errors import (
    AdjustmentBuiltOn,
    AdjustmentNotFound,
    AdjustmentsPending,
    AdjustmentStale,
    DemandTypeRequired,
    GridLoadFailed,
    GridNotReady,
    InvalidAdjustment,
    InvalidGridQuery,
    LocksExceedTotal,
    NothingToSpread,
    PlanVersionNotFound,
    PlanVersionWrongState,
    ScopeLocked,
)
from horizon.modules.planning.domain.grid import OUTSIDE, Bucket, Filter, Hierarchy
from horizon.modules.planning.http.grid import Code, LevelIn, starter
from horizon.modules.planning.http.live import TELL
from horizon.modules.planning.workflows.grid_load_starter import start_edits

router = api_router(tags=["planning"])

LISTED = 20  # the edits that an answer names, at most
UNSHARED = (Operation.UNDO, Operation.LOCK, Operation.UNLOCK)  # what no rule shares between series
_EDIT = Depends(require_permission(Permission.CONSENSUS_EDIT))
_REFUSALS = (
    PlanVersionNotFound,
    PlanVersionWrongState,
    InvalidGridQuery,
    InvalidAdjustment,
    NothingToSpread,
    DemandTypeRequired,
    GridNotReady,
    GridLoadFailed,
    ServingBusy,
    WorkflowsUnavailable,
)


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ScopeIn(LevelIn):
    codes: list[Code | None] = Field(
        min_length=1,
        max_length=200,
        description="Any of them; null, alone, for the series with no code at this level. The codes of a scope have a "
        "limit of about 30,000 characters",
    )

    def filter(self) -> Filter:
        if None in self.codes and len(self.codes) > 1:
            raise InvalidAdjustment("null stands alone")
        return Filter(self.level_of(), tuple(code or OUTSIDE for code in self.codes))


class PreviewIn(_Model):
    operation: Literal[Operation.SET_TOTAL, Operation.DELTA, Operation.SCALE] = Field(
        description="`set_total`: the scope adds up to `value`. `delta`: it adds up to `value` more, or less. `scale`: "
        "it is multiplied by `value`. The proportions between its series and periods stay"
    )
    value: float = Field(allow_inf_nan=False)
    scope: list[ScopeIn] = Field(
        max_length=32,
        description="A series passes all of them: the levels and codes of a cell's row, and the grid's filters. Empty: "
        "the whole plan",
    )
    first: date | None = Field(default=None, description="Only the plan's periods that start on this day or later")
    last: date | None = Field(default=None, description="Only the plan's periods that start on this day or before")
    demand_type: DemandType | None = Field(
        default=None, description="Needed when the plan's series are of several demand types"
    )
    rule: Rule = Field(
        default=Rule.PROPORTIONAL,
        description="How the edit is shared between the series of the scope. `proportional`: by what each has in the "
        "plan or, when that is all zero, in the forecast, then in the last year's history, then equally; a series at "
        "zero stays there while others are not. `equal`: the same for each, also for those at zero. `reference`: by "
        "what each sold in the last periods before the plan. The last two keep the scope's shape over time and take a "
        "`set_total`, or a `delta` that is not below zero",
    )
    reference_periods: int | None = Field(
        default=None,
        ge=1,
        le=max(YEAR.values()),
        description="Of the rule `reference`: how many of the plan's own periods, right before its first one, to look "
        "at. At most a year of them, 52 weeks or 12 months, which is what it is when left out",
    )

    def asked(self) -> Asked:
        scope = tuple(one.filter() for one in self.scope)
        asked = (self.operation, self.value, scope, self.first, self.last, self.demand_type)
        return Asked(*asked, self.rule, self.reference_periods)


Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500, pattern=r"^[^\x00]*$")]


class AdjustmentIn(PreviewIn):
    base_seq: int = Field(ge=0, description="The `seq` of the numbers that its author saw")
    reason: Reason


class UndoIn(_Model):
    reason: Reason


class ScopeOut(_Model):
    hierarchy: Hierarchy
    level: int
    codes: list[str | None]


class AdjustmentOut(_Model):
    id: UUID
    seq: int = Field(description="Its place among the version's edits, which are applied in this order")
    base_seq: int
    operation: Operation = Field(
        description="`undo` takes back what an earlier edit added. `lock` keeps the cells of its scope as they are in "
        "every edit after it, until an `unlock`"
    )
    value: float = Field(description="Of an undo: what it adds in all. Of a lock and an unlock: 0")
    undoes: int | None = Field(
        description="The `seq` of the edit that an undo takes back, or of the lock that an unlock does; null for the "
        "others"
    )
    carried_from: int | None = Field(
        description="The `seq` that it has in the version this one was made from (`based_on`); null when made here"
    )
    scope: list[ScopeOut]
    first: date = Field(description="The start of its first period")
    last: date = Field(description="The start of its last period")
    demand_type: DemandType | None
    rule: Rule | None = Field(
        description="How it is shared between the series of the scope; null for an undo, a lock and an unlock"
    )
    reference_periods: int | None = Field(
        description="Of the rule `reference`: the periods before the plan it looks at"
    )
    basis: Basis | None = Field(
        description="What it was shared by, once applied: `consensus`, the plan's own values, `statistical`, the "
        "forecast's, `history`, what each series sold, or `equal`. Null for an undo, and for an edit made before there "
        "were rules"
    )
    reason: str
    created_by: str
    created_at: datetime
    status: EditStatus = Field(description="A failed edit changed nothing")
    series: int | None = Field(description="How many series it changed, once applied: a lock, none")
    delta: float | None = Field(description="What it added in all, once applied")
    error_code: str | None = Field(
        description="Why it failed: `nothing_to_spread` or `invalid_adjustment` after the edits before it, "
        "`scope_locked` or `locks_exceed_total` when the locks before it leave it no room, "
        "`periods_gone` or `demand_type_required` when an edit of an earlier version does not fit the run, or "
        "`not_applied` for a fault of the service"
    )

    @classmethod
    def of(cls, edit: Edit) -> AdjustmentOut:
        change = edit.change
        scope = [
            ScopeOut(hierarchy=one.at.hierarchy, level=one.at.level, codes=[code or None for code in one.codes])
            for one in change.scope
        ]
        return cls(
            id=edit.id,
            seq=edit.seq,
            base_seq=edit.base_seq,
            operation=change.operation,
            value=change.value,
            undoes=edit.undoes,
            carried_from=edit.carried_from,
            scope=scope,
            first=change.first,
            last=change.last,
            demand_type=change.demand_type,
            rule=change.rule or (None if change.operation in UNSHARED else Rule.PROPORTIONAL),
            reference_periods=change.reference_periods,
            basis=edit.basis,
            reason=edit.reason,
            created_by=edit.created_by,
            created_at=edit.created_at,
            status=edit.status,
            series=edit.series,
            delta=edit.delta,
            error_code=edit.error_code,
        )


class CreatedAdjustmentOut(AdjustmentOut):
    unseen: list[AdjustmentOut] = Field(
        description=f"The edits after `base_seq` that changed the same scope, the newest {LISTED}: this one applies on "
        "top of them"
    )


class CarriedAdjustmentOut(AdjustmentOut):
    delta_before: float = Field(description="What it added in all in the earlier version; `delta` is what it adds here")


class PreviewOut(_Model):
    seq: int = Field(description="The edits that these numbers include. Send it as the edit's `base_seq`")
    before: float = Field(description="What the scope adds up to in these periods, locked cells included")
    after: float
    statistical: float = Field(description="What it adds up to in the forecast, without edits")
    locked: float = Field(
        description="What the locked cells of the scope have, which the edit does not change: the lowest total possible"
    )
    basis: Basis = Field(
        description="What the edit is shared by: `consensus`, the plan's own values, `statistical`, the forecast's, "
        "`history`, what each series sold before the plan, or `equal`"
    )
    series: int = Field(description="In the scope")
    series_locked: int = Field(description="Those with every period of the edit locked: they have no part in it")
    series_partly_locked: int = Field(description="Those with some of the edit's periods locked")
    series_changed: int
    series_at_zero: int = Field(
        description="Those that stay at zero, and are not locked: they have no part in the edit"
    )
    series_from_zero: int = Field(description="Those at zero that get something")
    series_to_zero: int = Field(description="Those with something now that are left with nothing")
    bucket: Bucket = Field(description="The plan's own periods, which `reference_periods` counts")
    others: list[AdjustmentOut] = Field(description=f"The edits of the same scope, the newest {LISTED}")

    @classmethod
    def of(cls, found: Preview) -> PreviewOut:
        totals, effect = found.measured.totals, found.effect
        return cls(
            seq=found.measured.seq,
            before=effect.before,
            after=effect.after,
            statistical=totals.statistical + totals.locked_statistical,
            locked=totals.locked,
            basis=effect.basis,
            series=totals.series + totals.locked_whole,
            series_locked=totals.locked_whole,
            series_partly_locked=totals.locked_partly,
            series_changed=effect.changed,
            series_at_zero=effect.at_zero,
            series_from_zero=effect.from_zero,
            series_to_zero=effect.to_zero,
            bucket=found.measured.bucket,
            others=[AdjustmentOut.of(edit) for edit in found.others[:LISTED]],
        )


@router.post(
    "/plan-versions/{plan_version_id}/adjustments:preview",
    response_model=PreviewOut,
    dependencies=[_EDIT, Depends(not_idempotent("a read: it changes nothing")), Depends(whole_tenant)],
    openapi_extra=cost(5),
)
@not_audited("a read: it says what an edit would do")
@raises(*_REFUSALS, ScopeLocked, LocksExceedTotal, AdjustmentsPending)
async def preview_plan_adjustment(
    plan_version_id: UUID,
    body: PreviewIn,
    request: Request,
    identity: Identity,
    database: Database,
    serving: ServingStore,
    workflows: WorkflowsIfAny,
) -> Response:
    """What an edit would do now. It changes nothing. `409 locks_exceed_total` adds `locked`, what the locked
    cells of the scope have: the lowest total possible."""
    measured = await service.measure(
        database, serving, identity.tenant, plan_version_id, body.asked(), start_load=starter(workflows)
    )
    try:
        found = PreviewOut.of(await service.preview(database, identity.tenant, measured))
    except LocksExceedTotal as refused:
        return _below_locked(refused, request)
    return JSONResponse(found.model_dump(mode="json"))


@router.post(
    "/plan-versions/{plan_version_id}/adjustments",
    status_code=202,
    response_model=CreatedAdjustmentOut,
    dependencies=[_EDIT, TELL, Depends(whole_tenant)],
    openapi_extra=cost(5),
)
@audited("plan_version.adjusted")
@raises(*_REFUSALS, AdjustmentStale, ScopeLocked, LocksExceedTotal, AdjustmentsPending)
async def create_plan_adjustment(
    plan_version_id: UUID,
    body: AdjustmentIn,
    request: Request,
    identity: Identity,
    actor: Caller,
    idempotent: Annotated[IdempotentRequest, Depends(idempotency)],
    database: Database,
    serving: ServingStore,
    workflows: WorkflowsIfAny,
) -> Response:
    """Edit a draft at any level of its hierarchies. The edit is applied in the background, in the order of `seq`:
    `grid:query` says which `seq` its numbers include. A `set_total` over edits after `base_seq` in the same scope is
    refused with `409 adjustment_stale`, which adds `current`, the scope's total after the edits up to `seq`, and
    `adjustments`, those edits. The locked cells of the scope stay as they are, and the others carry all of the
    change: `409 scope_locked` when there are none, and `409 locks_exceed_total`, which adds `locked`, for a total under
    what the locked ones have. Send an `Idempotency-Key`: the same edit is then made once."""
    measured = await service.measure(
        database, serving, identity.tenant, plan_version_id, body.asked(), start_load=starter(workflows)
    )
    try:
        async with database.transaction(identity.tenant) as connection:

            async def create() -> Response:
                edit, unseen = await service.add_edit_in(
                    connection, identity.tenant, measured, body.base_seq, body.reason, actor=actor
                )
                made = CreatedAdjustmentOut(**AdjustmentOut.of(edit).model_dump(), unseen=_newest(unseen))
                return JSONResponse(made.model_dump(mode="json"), 202)

            response = await idempotent.respond(connection, create)
    except AdjustmentStale as stale:
        return stale_problem(stale, request)
    except LocksExceedTotal as refused:
        return _below_locked(refused, request)
    if response.status_code == 202:  # after the commit: the worker finds the edit. A replay asks for it again.
        await start_edits(workflows, identity.tenant, plan_version_id, json.loads(bytes(response.body))["seq"])
    return response


@router.post(
    "/plan-versions/{plan_version_id}/adjustments/{adjustment_id}:undo",
    status_code=202,
    response_model=AdjustmentOut,
    dependencies=[_EDIT, TELL, Depends(whole_tenant)],
)
@audited("plan_version.adjusted")
@raises(
    PlanVersionNotFound,
    AdjustmentNotFound,
    PlanVersionWrongState,
    InvalidAdjustment,
    AdjustmentBuiltOn,
    AdjustmentsPending,
    WorkflowsUnavailable,
)
async def undo_plan_adjustment(
    plan_version_id: UUID,
    adjustment_id: UUID,
    body: UndoIn,
    request: Request,
    identity: Identity,
    actor: Caller,
    idempotent: Annotated[IdempotentRequest, Depends(idempotency)],
    database: Database,
    workflows: WorkflowsIfAny,
) -> Response:
    """Take an edit of a draft back: a new edit, `undo`, that takes away exactly what it added, applied in the
    background as any other. While later edits of the same scope stand on it, it is refused with `409
    adjustment_built_on`, which adds `adjustments`, those edits: undo them first, the newest first. An undo can be
    undone. Send an `Idempotency-Key`: the same request is then one undo."""
    try:
        async with database.transaction(identity.tenant) as connection:

            async def create() -> Response:
                undo = await service.undo_edit_in(
                    connection, identity.tenant, plan_version_id, adjustment_id, body.reason, actor=actor
                )
                return JSONResponse(AdjustmentOut.of(undo).model_dump(mode="json"), 202)

            response = await idempotent.respond(connection, create)
    except AdjustmentBuiltOn as refused:
        extra = {"adjustments": [edit.model_dump(mode="json") for edit in _newest(refused.edits)]}
        return problem(AdjustmentBuiltOn, detail=str(refused), instance=request.url.path, extra=extra)
    except AdjustmentsPending:  # their workflow may have been lost
        last = await service.last_edit(database, identity.tenant, plan_version_id)
        await start_edits(workflows, identity.tenant, plan_version_id, last)
        raise
    if response.status_code == 202:  # after the commit, as above
        await start_edits(workflows, identity.tenant, plan_version_id, json.loads(bytes(response.body))["seq"])
    return response


@router.get(
    "/plan-versions/{plan_version_id}/adjustments",
    dependencies=[Depends(require_permission(Permission.DATA_READ)), Depends(whole_tenant)],
)
@raises(PlanVersionNotFound)
async def list_plan_adjustments(
    plan_version_id: UUID, identity: Identity, database: Database, page: Annotated[PageParams, Depends(page_params)]
) -> CursorPage[AdjustmentOut]:
    """The version's edits, the newest first."""
    found, cursor = await service.list_edits(database, identity.tenant, plan_version_id, page)
    return CursorPage(items=[AdjustmentOut.of(edit) for edit in found], next_cursor=cursor)


@router.get(
    "/plan-versions/{plan_version_id}/carried-adjustments",
    dependencies=[Depends(require_permission(Permission.DATA_READ)), Depends(whole_tenant)],
)
@raises(PlanVersionNotFound, AdjustmentsPending, WorkflowsUnavailable)
async def list_carried_adjustments(
    plan_version_id: UUID,
    identity: Identity,
    database: Database,
    workflows: WorkflowsIfAny,
    page: Annotated[PageParams, Depends(page_params)],
    threshold: Annotated[
        float, Query(ge=0, le=1000, allow_inf_nan=False, description="A share of `delta_before`: 0.1 is 10 %")
    ] = 0.1,
) -> CursorPage[CarriedAdjustmentOut]:
    """Of the edits that the version took from the one it was made from, those to look at, in order: the ones that could
    not be applied (`failed`), those shared by something else than there (`basis`), and those whose effect, `delta`,
    changed by more than `threshold`. Empty for a version that was not made from another. `409 adjustments_pending`
    until all of them are applied."""
    try:
        found, cursor = await service.list_carried(database, identity.tenant, plan_version_id, threshold, page)
    except AdjustmentsPending:  # their workflow may have been lost
        last = await service.lost_edits(database, identity.tenant, plan_version_id)
        if last is not None:
            await start_edits(workflows, identity.tenant, plan_version_id, last)
        raise
    items = [CarriedAdjustmentOut(**AdjustmentOut.of(edit).model_dump(), delta_before=before) for edit, before in found]
    return CursorPage(items=items, next_cursor=cursor)


def stale_problem(stale: AdjustmentStale, request: Request) -> Response:
    found = [edit.model_dump(mode="json") for edit in _newest(stale.edits)]
    extra = {"current": stale.current, "seq": stale.seq, "adjustments": found}
    return problem(AdjustmentStale, detail=str(stale), instance=request.url.path, extra=extra)


def _below_locked(refused: LocksExceedTotal, request: Request) -> Response:
    extra = {"locked": refused.locked}
    return problem(LocksExceedTotal, detail=str(refused), instance=request.url.path, extra=extra)


def _newest(edits: Sequence[Edit]) -> list[AdjustmentOut]:
    return [AdjustmentOut.of(edit) for edit in reversed(edits[-LISTED:])]
