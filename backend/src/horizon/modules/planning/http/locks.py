"""The routes of a plan version's locks (issue #506, 05-planning-engine §5.6, 09-api-design §4). Keep handlers thin."""

from __future__ import annotations

import json
from datetime import date
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from horizon.core.auditing import audited, not_audited
from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.data_scope import whole_tenant
from horizon.core.http.errors import ServingBusy, WorkflowsUnavailable
from horizon.core.http.idempotency import IdempotentRequest, idempotency, not_idempotent
from horizon.core.http.identity import Identity
from horizon.core.http.pagination import CursorPage, PageParams, page_params
from horizon.core.http.permissions import require_permission
from horizon.core.http.rate_limits import cost
from horizon.core.http.resources import Database, ServingStore, WorkflowsIfAny
from horizon.core.permissions import Permission
from horizon.modules.audit.api import Caller
from horizon.modules.planning.application import edits as service
from horizon.modules.planning.application.edits import Asked, Cells
from horizon.modules.planning.domain.demand_types import DemandType
from horizon.modules.planning.domain.edits import Operation
from horizon.modules.planning.domain.errors import (
    AdjustmentNotFound,
    AdjustmentStale,
    DemandTypeRequired,
    GridLoadFailed,
    GridNotReady,
    InvalidAdjustment,
    InvalidGridQuery,
    PlanVersionNotFound,
    PlanVersionWrongState,
    TooManyLocks,
)
from horizon.modules.planning.http.edits import AdjustmentOut, Reason, ScopeIn, stale_problem
from horizon.modules.planning.http.grid import starter
from horizon.modules.planning.http.live import TELL
from horizon.modules.planning.workflows.grid_load_starter import start_edits

router = api_router(tags=["planning"])

_EDIT = Depends(require_permission(Permission.CONSENSUS_EDIT))


class LocksQueryIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope: list[ScopeIn] = Field(
        max_length=32, description="As of an edit: a series passes all of them. Empty: the whole plan"
    )
    first: date | None = Field(default=None, description="Only the plan's periods that start on this day or later")
    last: date | None = Field(default=None, description="Only the plan's periods that start on this day or before")
    demand_type: DemandType | None = Field(
        default=None, description="Needed when the plan's series are of several demand types"
    )


class LockIn(LocksQueryIn):
    scope: list[ScopeIn] = Field(
        max_length=32,
        description="As of an edit: a series passes all of them. Empty: the whole plan. What the plan's hierarchies "
        "have there is locked, at whatever level an edit is made",
    )
    base_seq: int = Field(ge=0, description="The `seq` of the numbers that its author saw")
    reason: Reason


class LocksOut(BaseModel):
    demand_type: DemandType | None = Field(description="As in the grid")
    items: list[AdjustmentOut] = Field(description="The newest first")


class UnlockIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: Reason


@router.post(
    "/plan-versions/{plan_version_id}/locks",
    status_code=202,
    response_model=AdjustmentOut,
    dependencies=[_EDIT, TELL, Depends(whole_tenant)],
    openapi_extra=cost(5),
)
@audited("plan_version.adjusted")
@raises(
    PlanVersionNotFound,
    PlanVersionWrongState,
    InvalidGridQuery,
    InvalidAdjustment,
    DemandTypeRequired,
    GridNotReady,
    GridLoadFailed,
    AdjustmentStale,
    TooManyLocks,
    ServingBusy,
    WorkflowsUnavailable,
)
async def lock_plan_cells(
    plan_version_id: UUID,
    body: LockIn,
    request: Request,
    identity: Identity,
    actor: Caller,
    idempotent: Annotated[IdempotentRequest, Depends(idempotency)],
    database: Database,
    serving: ServingStore,
    workflows: WorkflowsIfAny,
) -> Response:
    """Lock cells of a draft: no edit after it changes them, whoever makes it and at any level. It is an event of the
    log of edits, with its place in their order. Over edits after `base_seq` in the same scope it is refused with `409
    adjustment_stale`, as a total is: nobody locks a number they have not seen. Send an `Idempotency-Key`: the same
    request is then one lock."""
    scope = tuple(one.filter() for one in body.scope)
    asked = Asked(Operation.LOCK, 0.0, scope, body.first, body.last, body.demand_type, rule=None)
    measured = await service.measure(
        database, serving, identity.tenant, plan_version_id, asked, start_load=starter(workflows)
    )
    try:
        async with database.transaction(identity.tenant) as connection:

            async def create() -> Response:
                lock, _ = await service.add_edit_in(
                    connection, identity.tenant, measured, body.base_seq, body.reason, actor=actor
                )
                return JSONResponse(AdjustmentOut.of(lock).model_dump(mode="json"), 202)

            response = await idempotent.respond(connection, create)
    except AdjustmentStale as stale:
        return stale_problem(stale, request)
    if response.status_code == 202:  # after the commit: the worker finds the lock. A replay asks for it again.
        await start_edits(workflows, identity.tenant, plan_version_id, json.loads(bytes(response.body))["seq"])
    return response


@router.post(
    "/plan-versions/{plan_version_id}/locks/{lock_id}:unlock",
    status_code=202,
    response_model=AdjustmentOut,
    dependencies=[_EDIT, TELL, Depends(whole_tenant)],
)
@audited("plan_version.adjusted")
@raises(PlanVersionNotFound, AdjustmentNotFound, PlanVersionWrongState, InvalidAdjustment, WorkflowsUnavailable)
async def unlock_plan_cells(
    plan_version_id: UUID,
    lock_id: UUID,
    body: UnlockIn,
    identity: Identity,
    actor: Caller,
    idempotent: Annotated[IdempotentRequest, Depends(idempotency)],
    database: Database,
    workflows: WorkflowsIfAny,
) -> Response:
    """Take a lock of a draft away, whoever made it: the edits after this one may change its cells again, unless another
    lock has them too. Send an `Idempotency-Key`: the same request is then one unlock."""
    async with database.transaction(identity.tenant) as connection:

        async def create() -> Response:
            unlock = await service.unlock_in(
                connection, identity.tenant, plan_version_id, lock_id, body.reason, actor=actor
            )
            return JSONResponse(AdjustmentOut.of(unlock).model_dump(mode="json"), 202)

        response = await idempotent.respond(connection, create)
    if response.status_code == 202:  # after the commit, as above
        await start_edits(workflows, identity.tenant, plan_version_id, json.loads(bytes(response.body))["seq"])
    return response


@router.get(
    "/plan-versions/{plan_version_id}/locks",
    dependencies=[Depends(require_permission(Permission.DATA_READ)), Depends(whole_tenant)],
)
@raises(PlanVersionNotFound)
async def list_plan_locks(
    plan_version_id: UUID, identity: Identity, database: Database, page: Annotated[PageParams, Depends(page_params)]
) -> CursorPage[AdjustmentOut]:
    """The version's locks in force, the newest first. Those that were taken away are in the list of its edits."""
    found, cursor = await service.list_locks(database, identity.tenant, plan_version_id, page)
    return CursorPage(items=[AdjustmentOut.of(lock) for lock in found], next_cursor=cursor)


@router.post(
    "/plan-versions/{plan_version_id}/locks:query",
    dependencies=[
        Depends(require_permission(Permission.DATA_READ)),
        Depends(not_idempotent("a read: it changes nothing")),
        Depends(whole_tenant),
    ],
    openapi_extra=cost(5),
)
@not_audited("a read: it may start the load of the plan version for the grid, which changes no tenant data")
@raises(
    PlanVersionNotFound,
    InvalidGridQuery,
    InvalidAdjustment,
    DemandTypeRequired,
    GridNotReady,
    GridLoadFailed,
    ServingBusy,
    WorkflowsUnavailable,
)
async def query_plan_locks(
    plan_version_id: UUID,
    body: LocksQueryIn,
    identity: Identity,
    database: Database,
    serving: ServingStore,
    workflows: WorkflowsIfAny,
) -> LocksOut:
    """The version's locks in force that hold any of these cells, at whatever level they were made: those that have a
    series of the scope in one of the periods. They are all in one answer, since a version has at most 200."""
    cells = Cells(tuple(one.filter() for one in body.scope), body.first, body.last, body.demand_type)
    demand_type, found = await service.locks_holding(
        database, serving, identity.tenant, plan_version_id, cells, start_load=starter(workflows)
    )
    return LocksOut(demand_type=demand_type, items=[AdjustmentOut.of(lock) for lock in found])
