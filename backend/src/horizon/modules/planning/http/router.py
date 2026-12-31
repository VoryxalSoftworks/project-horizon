"""HTTP routes of plan versions (issue #29, 05-planning-engine §2, 09-api-design §2). Keep handlers thin.

- The tenant comes only from the verified access token; another tenant's version or run is not found (404).
- A planner (`consensus.edit`) makes a version and submits it. An approver (`plans.publish`) sends it back to draft,
  publishes it and freezes it. Any role reads.
- A plan with a demand review is not submitted: it goes to review when the last owner signs off (`demand_review.py`).
- A move takes the `ETag` its caller read (`If-Match`), so an approver publishes only what they saw. `*` asks for any
  revision.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from horizon.core.auditing import audited
from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.errors import WorkflowsUnavailable
from horizon.core.http.idempotency import IdempotentRequest, idempotency, not_idempotent
from horizon.core.http.identity import Identity
from horizon.core.http.pagination import CursorPage, PageParams, page_params
from horizon.core.http.permissions import require_permission
from horizon.core.http.preconditions import IfMatch, quoted
from horizon.core.http.resources import Database, WorkflowsIfAny
from horizon.core.permissions import Permission
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.conventions import TenantWorkflows
from horizon.modules.audit.api import Caller
from horizon.modules.planning.application import versions as service
from horizon.modules.planning.application.edits import last_edit
from horizon.modules.planning.domain.demand_types import DemandType
from horizon.modules.planning.domain.errors import (
    AdjustmentsPending,
    DemandReviewOpen,
    PlanInSopCycle,
    PlanVersionNotFound,
    PlanVersionWrongState,
    RunOfAnotherScope,
)
from horizon.modules.planning.domain.versions import Move, PlanStatus, PlanVersion
from horizon.modules.planning.http.live import TELL
from horizon.modules.planning.workflows.grid_load_starter import start_edits, start_grid_load, try_start_edits

logger = logging.getLogger(__name__)

router = api_router(tags=["planning"])

READ = Depends(require_permission(Permission.DATA_READ))
EDIT = Depends(require_permission(Permission.CONSENSUS_EDIT))
PUBLISH = Depends(require_permission(Permission.PLANS_PUBLISH))
ONCE = Depends(not_idempotent("If-Match names the version's revision, so a repeated move is refused"))

NO_NUL = r"^[^\x00]*$"  # PostgreSQL text holds none
SCOPE_PATTERN = "^[a-z][a-z0-9_-]{0,63}$"  # as a forecast run's

ETAG = {"ETag": {"description": "The revision, for If-Match (09-api-design §3.5)", "schema": {"type": "string"}}}


def _in_cycle(request: Request) -> service.InCycle:
    """The sop module's, which the entrypoint sets. Without it no plan moves."""
    found: service.InCycle = request.app.state.plan_in_cycle
    return found


InCycle = Annotated[service.InCycle, Depends(_in_cycle)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200, pattern=NO_NUL)]


class PlanVersionIn(_Model):
    run_id: UUID = Field(description="The published forecast run of its scope. The version keeps it")
    name: Name


class PlanVersionCopyIn(_Model):
    name: Name
    run_id: UUID | None = Field(
        default=None,
        description="The published forecast run of the same scope, to apply the edits to it. Without it, the copy "
        "stays on the earlier version's run",
    )


class PlanVersionOut(_Model):
    id: UUID
    scope: str = Field(description="The forecast run's")
    version: int = Field(description="1, 2, 3… within the scope")
    name: str
    run_id: UUID
    based_on: UUID | None = Field(description="The earlier version whose edits it was made with, if any")
    hierarchies: dict[str, int] = Field(
        description="The version of each hierarchy the plan was made with, by the hierarchy's name"
    )
    demand_types: list[DemandType] | None = Field(
        description="The demand types of the run's series: with several, the grid needs one named. Empty when they "
        "have none; null while they are not recorded, before the plan's first grid query"
    )
    status: str = Field(description="draft, in_review, published, superseded or frozen")
    created_at: datetime
    created_by: str
    submitted_at: datetime | None = Field(description="The last time, also when it was sent back to draft since")
    submitted_by: str | None
    published_at: datetime | None
    published_by: str | None
    freezes_at: datetime | None = Field(
        description="When a published version freezes by itself, as its first period begins. Null before that"
    )
    superseded_at: datetime | None
    frozen_at: datetime | None
    frozen_by: str | None

    @classmethod
    def of(cls, version: PlanVersion) -> PlanVersionOut:
        return cls(
            id=version.id,
            scope=version.scope,
            version=version.version,
            name=version.name,
            run_id=version.run_id,
            based_on=version.based_on,
            hierarchies=dict(version.hierarchies),
            demand_types=None if version.demand_types is None else list(version.demand_types),
            status=version.status.value,
            created_at=version.created_at,
            created_by=version.created_by,
            submitted_at=version.submitted_at,
            submitted_by=version.submitted_by,
            published_at=version.published_at,
            published_by=version.published_by,
            freezes_at=version.freezes_at,
            superseded_at=version.superseded_at,
            frozen_at=version.frozen_at,
            frozen_by=version.frozen_by,
        )


async def _prepare_grid(workflows: TenantWorkflows | None, context: TenantContext, version_id: UUID) -> None:
    """Have the grid ready for the version's first query. That query starts the load itself when this could not."""
    try:
        await start_grid_load(workflows, context, version_id)
    except Exception as error:  # noqa: BLE001 - the version is made: nothing here may turn its 201 into an error
        extra = {"plan_version_id": str(version_id), "error": type(error).__name__}
        logger.warning("the grid's load was not started", extra=extra)


def creation_router(run_pinner: Callable[[], service.PinRun]) -> APIRouter:
    """The routes that make a version. `run_pinner` is the forecasting module's dependency (`service.PinRun`)."""
    creation = api_router(tags=["planning"])

    @creation.post("/plan-versions", status_code=201, response_model=PlanVersionOut, dependencies=[EDIT])
    @audited("plan_version.created")
    @raises()
    async def create_plan_version(
        body: PlanVersionIn,
        identity: Identity,
        actor: Caller,
        idempotent: Annotated[IdempotentRequest, Depends(idempotency)],
        database: Database,
        workflows: WorkflowsIfAny,
        pin_run: service.PinRun = Depends(run_pinner),  # noqa: B008 - an argument, so not in the annotation
    ) -> Response:
        """Make a draft on its scope's published forecast run, with the latest version of each hierarchy."""
        async with database.transaction(identity.tenant) as connection:

            async def create() -> Response:
                version = await service.create_version_in(
                    connection, identity.tenant, body.run_id, body.name, pin_run=pin_run, actor=actor
                )
                location = {"Location": f"/v1/plan-versions/{version.id}"}
                return JSONResponse(PlanVersionOut.of(version).model_dump(mode="json"), 201, location)

            response = await idempotent.respond(connection, create)
        if response.status_code == 201:  # after the commit: the load finds the version. A replay asks for it again.
            await _prepare_grid(workflows, identity.tenant, UUID(json.loads(bytes(response.body))["id"]))
        return response

    @creation.post(
        "/plan-versions/{plan_version_id}:copy", status_code=201, response_model=PlanVersionOut, dependencies=[EDIT]
    )
    @audited("plan_version.created")
    @raises(PlanVersionNotFound, AdjustmentsPending, RunOfAnotherScope, WorkflowsUnavailable)
    async def copy_plan_version(
        plan_version_id: UUID,
        body: PlanVersionCopyIn,
        identity: Identity,
        actor: Caller,
        idempotent: Annotated[IdempotentRequest, Depends(idempotency)],
        database: Database,
        workflows: WorkflowsIfAny,
        pin_run: service.PinRun = Depends(run_pinner),  # noqa: B008 - as above
    ) -> Response:
        """Make a draft from a version in any state, which does not change. The draft gets that version's edits, without
        those that failed or were undone, as edits of its own (`carried_from`), applied in the background: until then
        the grid says `pending`. On another run, totals keep their target and relative edits apply to the new
        forecast; `carried-adjustments` reports what changed. `409 adjustments_pending` while the earlier version's own
        edits are being applied. Send an `Idempotency-Key`: the same request then makes one draft."""
        try:
            async with database.transaction(identity.tenant) as connection:

                async def create() -> Response:
                    version = await service.copy_version_in(
                        connection,
                        identity.tenant,
                        plan_version_id,
                        body.run_id,
                        body.name,
                        pin_run=pin_run,
                        actor=actor,
                    )
                    location = {"Location": f"/v1/plan-versions/{version.id}"}
                    return JSONResponse(PlanVersionOut.of(version).model_dump(mode="json"), 201, location)

                response = await idempotent.respond(connection, create)
        except AdjustmentsPending:  # their workflow may have been lost
            last = await last_edit(database, identity.tenant, plan_version_id)
            await start_edits(workflows, identity.tenant, plan_version_id, last)
            raise
        if response.status_code == 201:  # after the commit, as above. The worker loads the version before its edits,
            # and the grid asks again for edits that it could not start.
            version_id = UUID(json.loads(bytes(response.body))["id"])
            last = await last_edit(database, identity.tenant, version_id)
            if last:
                await try_start_edits(workflows, identity.tenant, version_id, last)
            else:
                await _prepare_grid(workflows, identity.tenant, version_id)
        return response

    return creation


@router.get("/plan-versions", dependencies=[READ])
@raises()
async def list_plan_versions(
    identity: Identity,
    database: Database,
    page: Annotated[PageParams, Depends(page_params)],
    scope: Annotated[str | None, Query(pattern=SCOPE_PATTERN, description="Only this scope's")] = None,
    status: Annotated[PlanStatus | None, Query(description="Only those in this state")] = None,
) -> CursorPage[PlanVersionOut]:
    """The newest first."""
    found, cursor = await service.list_versions(database, identity.tenant, page, scope=scope, status=status)
    return CursorPage(items=[PlanVersionOut.of(version) for version in found], next_cursor=cursor)


@router.get("/plan-versions/{plan_version_id}", responses={200: {"headers": ETAG}}, dependencies=[READ])
@raises(PlanVersionNotFound)
async def read_plan_version(
    plan_version_id: UUID, identity: Identity, database: Database, response: Response
) -> PlanVersionOut:
    return _answer(await service.get_version(database, identity.tenant, plan_version_id), response)


@router.post(
    "/plan-versions/{plan_version_id}:submit", responses={200: {"headers": ETAG}}, dependencies=[EDIT, ONCE, TELL]
)
@audited("plan_version.submitted")
@raises(PlanVersionNotFound, PlanVersionWrongState, AdjustmentsPending, DemandReviewOpen, WorkflowsUnavailable)
async def submit_plan_version(
    plan_version_id: UUID,
    expected: IfMatch,
    identity: Identity,
    actor: Caller,
    database: Database,
    workflows: WorkflowsIfAny,
    in_cycle: InCycle,
    response: Response,
) -> PlanVersionOut:
    """Send a draft to review. Its edits are applied first: `409 adjustments_pending` until they are. One with a demand
    review goes when its last owner signs it off: `409 demand_review_open`."""
    try:
        moved = await service.move_version(
            database, identity.tenant, plan_version_id, Move.SUBMIT, expected=expected, actor=actor, in_cycle=in_cycle
        )
    except AdjustmentsPending:  # their workflow may have been lost
        last = await last_edit(database, identity.tenant, plan_version_id)
        await start_edits(workflows, identity.tenant, plan_version_id, last)
        raise
    return _answer(moved, response)


@router.post(
    "/plan-versions/{plan_version_id}:reopen", responses={200: {"headers": ETAG}}, dependencies=[PUBLISH, ONCE, TELL]
)
@audited("plan_version.reopened")
@raises(PlanVersionNotFound, PlanVersionWrongState, PlanInSopCycle)
async def reopen_plan_version(
    plan_version_id: UUID,
    expected: IfMatch,
    identity: Identity,
    actor: Caller,
    database: Database,
    in_cycle: InCycle,
    response: Response,
) -> PlanVersionOut:
    """Send a version under review back to draft. The owners of its demand review, if it has one, sign again.
    `409 plan_in_sop_cycle` for one in a running S&OP cycle: reopen the cycle's demand stage."""
    moved = await service.move_version(
        database, identity.tenant, plan_version_id, Move.REOPEN, expected=expected, actor=actor, in_cycle=in_cycle
    )
    return _answer(moved, response)


@router.post(
    "/plan-versions/{plan_version_id}:publish", responses={200: {"headers": ETAG}}, dependencies=[PUBLISH, ONCE, TELL]
)
@audited("plan_version.published", "plan_version.superseded")
@raises(PlanVersionNotFound, PlanVersionWrongState, PlanInSopCycle)
async def publish_plan_version(
    plan_version_id: UUID,
    expected: IfMatch,
    identity: Identity,
    actor: Caller,
    database: Database,
    in_cycle: InCycle,
    response: Response,
) -> PlanVersionOut:
    """Publish a version under review. It never goes back to draft, and the scope's published version, if there is one,
    becomes `superseded`. A frozen one stays. `409 plan_in_sop_cycle` for one in a running S&OP cycle: its last stage
    publishes it."""
    moved = await service.move_version(
        database, identity.tenant, plan_version_id, Move.PUBLISH, expected=expected, actor=actor, in_cycle=in_cycle
    )
    return _answer(moved, response)


@router.post(
    "/plan-versions/{plan_version_id}:freeze", responses={200: {"headers": ETAG}}, dependencies=[PUBLISH, ONCE, TELL]
)
@audited("plan_version.frozen")
@raises(PlanVersionNotFound, PlanVersionWrongState)
async def freeze_plan_version(
    plan_version_id: UUID,
    expected: IfMatch,
    identity: Identity,
    actor: Caller,
    database: Database,
    in_cycle: InCycle,
    response: Response,
) -> PlanVersionOut:
    """Freeze a published version: no later publication supersedes it."""
    moved = await service.move_version(
        database, identity.tenant, plan_version_id, Move.FREEZE, expected=expected, actor=actor, in_cycle=in_cycle
    )
    return _answer(moved, response)


def _answer(version: PlanVersion, response: Response) -> PlanVersionOut:
    response.headers["ETag"] = quoted(version.tag)
    return PlanVersionOut.of(version)
