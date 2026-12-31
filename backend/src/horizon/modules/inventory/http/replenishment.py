"""The routes of purchase and transfer suggestions (issues #46 and #127, 06-inventory-optimization §6, 09-api-design
§4). Keep handlers thin. Releases of transfers are in `transfers`.

Any role reads them. `recommendations.manage`, the supply planner, asks for calculations, decides and releases. The
router needs the planning module's `published_plan`, which the entrypoint passes in."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from datetime import date, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from horizon.core.auditing import audited
from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.errors import Additions, WorkflowsUnavailable
from horizon.core.http.idempotency import IdempotentRequest, idempotency, not_idempotent
from horizon.core.http.identity import Identity
from horizon.core.http.pagination import CursorPage, PageParams, page_params
from horizon.core.http.permissions import require_permission
from horizon.core.http.problems import problem
from horizon.core.http.resources import Database, Workflows
from horizon.core.permissions import Permission
from horizon.core.tenancy import TenantContext
from horizon.modules.audit.api import Caller
from horizon.modules.inventory.application import automatic
from horizon.modules.inventory.application import recommendations as service
from horizon.modules.inventory.domain.errors import (
    CalculationNotFound,
    CalculationRunning,
    InvalidOrderQuantity,
    NothingToRelease,
    RecommendationChanged,
    RecommendationNotFound,
    ReleaseNotFound,
)
from horizon.modules.inventory.domain.recommendations import (
    MAX_DECISIONS,
    Calculation,
    CalculationStatus,
    Kind,
    LimitedBy,
    Recommendation,
    RejectionReason,
    Release,
    Seen,
    State,
    UnconvertedItem,
)
from horizon.modules.inventory.workflows.replenishment_starter import start_replenishment

READ = Depends(require_permission(Permission.DATA_READ))
MANAGE = Depends(require_permission(Permission.RECOMMENDATIONS_MANAGE))
AS_SEEN = Depends(not_idempotent("each names the revision it saw: a repeated one is refused and changes nothing"))
Code = Annotated[str | None, Query(min_length=1, max_length=64)]

router = api_router(tags=["inventory"])


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CalculationIn(_Model):
    plan_version_id: UUID = Field(description="A plan version that is published, or was until it froze")


class CalculationOut(_Model):
    id: UUID
    plan_version_id: UUID
    run_id: UUID = Field(description="The forecast run of the plan, whose inventory levels are used")
    edits_seq: int = Field(description="The last of the plan's edits that it counts")
    status: CalculationStatus
    error_code: str | None = Field(
        description="Why it failed: `inventory_balances_missing`, `inventory_balances_old`, `plan_without_locations`, "
        "`run_without_inventory_policies`, or `calculation_failed` for anything else"
    )
    created_at: datetime
    created_by: str
    finished_at: datetime | None
    order_date: date | None = Field(description="The day it counts from, in UTC; null until it completes")
    balance_day: date | None = Field(description="The day of the stock balances that it used")
    proposed: int | None = Field(description="How many purchases it proposes")
    transfers: int = Field(description="How many transfers it proposes; 0 until it completes")
    network_version: int | None = Field(description="The version of the supply network that it used; null without one")
    skipped: dict[str, int] | None = Field(
        description="The item-locations without a proposal, by reason: `enough_stock`, `ordered_recently`, "
        "`no_balance`, `no_longer_sold`, `no_lead_time`, `horizon_too_short`, `no_forecast`; and in a supply network "
        "`source_out_of_stock`, `source_no_balance`, `over_capacity`, `supply_cycle`, `source_not_in_network`, "
        "`no_unit_conversion` (the item cannot be counted in the unit of a limit) and `limit_not_countable` (an "
        "accepted transfer cannot, so what the limit leaves is unknown); `unconverted-items` names the items"
    )

    @classmethod
    def of(cls, one: Calculation) -> CalculationOut:
        return cls(**asdict(one))


class UnconvertedItemOut(_Model):
    item_code: str
    uom: str | None = Field(description="The item's own unit; null when master data does not describe the item")
    unit: str = Field(description="The unit of a limit, into which the item has no conversion")

    @classmethod
    def of(cls, one: UnconvertedItem) -> UnconvertedItemOut:
        return cls(item_code=one.item_code, uom=one.uom, unit=one.unit)


class RecommendationOut(_Model):
    """A purchase or a transfer to make. Quantities are in the item's unit."""

    id: UUID
    calculation_id: UUID
    kind: Kind
    state: State = Field(description="`expired`: still proposed, by a calculation that is no longer the newest")
    revision: int = Field(description="Grows with each change; a decision names the one it saw")
    item_code: str
    location_code: str = Field(description="Where it is needed")
    source_location_code: str | None = Field(description="Of a transfer: the location it leaves")
    order_date: date
    lead_time_days: float
    expected_receipt: date = Field(description="The order date and the lead time")
    quantity: float
    suggested_quantity: float = Field(description="What was calculated, whatever a planner changed since")
    requested_quantity: float | None = Field(
        description="Of a transfer: what the location asks for, before the stock of its source and the limits"
    )
    limited_by: LimitedBy | None = Field(description="What cut a transfer below `requested_quantity`")
    need: float = Field(description="What the position lacks to `order_up_to`, before the minimum and the lots")
    minimum_order_quantity: float | None
    lot_multiple: float | None
    position: float = Field(
        description="Stock that can be used, what is coming, and what was accepted here, less the plan's demand since "
        "the balance"
    )
    reorder_point: float
    order_up_to: float
    below_reorder_point: bool
    stockout_on: date | None = Field(description="When the plan's demand uses the position up; null when it never does")
    reason: RejectionReason | None = Field(description="Of a rejected one")
    decided_at: datetime | None
    decided_by: str | None
    release_id: UUID | None = Field(description="Of an exported one")

    @classmethod
    def of(cls, one: Recommendation) -> RecommendationOut:
        return cls(**asdict(one))


class SeenIn(_Model):
    id: UUID
    revision: int = Field(ge=1, le=2**31 - 1)


Chosen = Annotated[list[SeenIn], Field(min_length=1, max_length=MAX_DECISIONS)]


class DecisionIn(_Model):
    recommendations: Chosen


class RejectionIn(DecisionIn):
    reason: RejectionReason


class QuantityIn(_Model):
    revision: int = Field(ge=1, le=2**31 - 1)
    quantity: float = Field(gt=0, le=1e15, allow_inf_nan=False)


class DecisionOut(_Model):
    recommendations: list[RecommendationOut]

    @classmethod
    def of(cls, found: list[Recommendation]) -> DecisionOut:
        return cls(recommendations=[RecommendationOut.of(one) for one in found])


class ReleaseIn(_Model):
    recommendations: Chosen | None = Field(
        default=None, description="Accepted ones; without it all that are accepted, up to 50,000"
    )


class ReleaseOut(_Model):
    id: UUID
    created_at: datetime
    created_by: str
    lines: int

    @classmethod
    def of(cls, one: Release) -> ReleaseOut:
        return cls(id=one.id, created_at=one.created_at, created_by=one.created_by, lines=one.lines)


class ReleaseMade(ReleaseOut):
    left: int = Field(description="Accepted suggestions that are in no release yet")


class ReleaseLine(_Model):
    """A purchase for the ERP. `suggestion_id` never comes twice, in any release."""

    suggestion_id: UUID
    item_code: str
    location_code: str
    quantity: float
    order_date: date
    expected_receipt: date

    @classmethod
    def of(cls, one: Recommendation) -> ReleaseLine:
        return cls(
            suggestion_id=one.id,
            item_code=one.item_code,
            location_code=one.location_code,
            quantity=one.quantity,
            order_date=one.order_date,
            expected_receipt=one.expected_receipt,
        )


CHANGED: Additions = {RecommendationChanged: {"recommendations": list[RecommendationOut]}}  # by `changed_problem`


def changed_problem(refused: RecommendationChanged, request: Request) -> Response:
    """Adds the suggestions that changed, as they are now: a caller shows them instead of overwriting them."""
    now = [RecommendationOut.of(one).model_dump(mode="json") for one in refused.changed]
    extra = {"recommendations": now}
    return problem(RecommendationChanged, detail=str(refused), instance=request.url.path, extra=extra)


async def _answer(decision: Awaitable[list[Recommendation]], request: Request) -> DecisionOut | Response:
    try:
        return DecisionOut.of(await decision)
    except RecommendationChanged as refused:
        return changed_problem(refused, request)


def _seen(given: list[SeenIn]) -> list[Seen]:
    return [Seen(one.id, one.revision) for one in given]


def calculations_router(published_plan: Callable[..., service.FindPlan]) -> APIRouter:
    """The route that asks for a calculation. `published_plan` is the planning module's dependency."""
    calculations = api_router(tags=["inventory"])

    @calculations.post(
        "/replenishment-calculations", status_code=202, response_model=CalculationOut, dependencies=[MANAGE]
    )
    @audited("replenishment_calculation.requested")
    @raises(CalculationRunning, WorkflowsUnavailable)
    async def request_calculation(
        body: CalculationIn,
        identity: Identity,
        actor: Caller,
        idempotent: Annotated[IdempotentRequest, Depends(idempotency)],
        database: Database,
        workflows: Workflows,
        find_plan: service.FindPlan = Depends(published_plan),  # noqa: B008 - an argument, so not in the annotation
    ) -> Response:
        """Work out what to buy now, in the background, from a published plan and the newest stock balances. When it
        completes, its proposals replace those of the calculation before. One runs at a time: `409
        calculation_running`, which also starts that one again if it was lost."""
        context: TenantContext = identity.tenant
        run_id, edits_seq = await find_plan(context, body.plan_version_id)
        try:
            async with database.transaction(context) as connection:

                async def create() -> Response:
                    made = await service.request_calculation_in(
                        connection, context, body.plan_version_id, run_id, edits_seq, actor=actor
                    )
                    location = {"Location": f"/v1/replenishment-calculations/{made.id}"}
                    return JSONResponse(CalculationOut.of(made).model_dump(mode="json"), 202, location)

                response = await idempotent.respond(connection, create)
        except CalculationRunning:
            if (lost := await service.running(database, context)) is not None:
                await start_replenishment(workflows, context, lost)
            raise
        if response.status_code == 202:  # after the commit: the worker finds the row. A replay asks for it again.
            await start_replenishment(workflows, context, UUID(json.loads(bytes(response.body))["id"]))
        return response

    return calculations


@router.get("/replenishment-calculations", dependencies=[READ])
@raises()
async def list_replenishment_calculations(
    identity: Identity, database: Database, page: Annotated[PageParams, Depends(page_params)]
) -> CursorPage[CalculationOut]:
    """The newest first."""
    found, cursor = await service.list_calculations(database, identity.tenant, page)
    return CursorPage(items=[CalculationOut.of(one) for one in found], next_cursor=cursor)


@router.get("/replenishment-calculations/{calculation_id}", dependencies=[READ])
@raises(CalculationNotFound)
async def read_replenishment_calculation(
    calculation_id: UUID, identity: Identity, database: Database
) -> CalculationOut:
    return CalculationOut.of(await service.get_calculation(database, identity.tenant, calculation_id))


@router.get("/replenishment-calculations/{calculation_id}/unconverted-items", dependencies=[READ])
@raises(CalculationNotFound)
async def list_unconverted_items(
    calculation_id: UUID, identity: Identity, database: Database, page: Annotated[PageParams, Depends(page_params)]
) -> CursorPage[UnconvertedItemOut]:
    """The items that the calculation could not count in the unit of a limit, by code: the dataset `unit_conversions`
    lacks them. They stay for the last two calculations that completed, as proposals do."""
    found, cursor = await service.list_unconverted_items(database, identity.tenant, calculation_id, page)
    return CursorPage(items=[UnconvertedItemOut.of(one) for one in found], next_cursor=cursor)


@router.get("/recommendations", dependencies=[READ])
@raises()
async def list_recommendations(
    identity: Identity,
    database: Database,
    page: Annotated[PageParams, Depends(page_params)],
    state: State = State.PROPOSED,
    item_code: Code = None,
    location_code: Code = None,
    kind: Annotated[Kind, Query(description="Purchases, or the transfers of a supply network")] = Kind.PURCHASE,
    source_location_code: Code = None,
) -> CursorPage[RecommendationOut]:
    """The suggestions of a kind in one state: below the reorder point first, then those whose stock ends first."""
    found, cursor = await service.list_recommendations(
        *(database, identity.tenant, page, state, item_code, location_code),
        kind=kind,
        source_location_code=source_location_code,
    )
    return CursorPage(items=[RecommendationOut.of(one) for one in found], next_cursor=cursor)


@router.put("/recommendations/{recommendation_id}/quantity", response_model=RecommendationOut, dependencies=[MANAGE])
@audited("recommendation.changed")
@raises(RecommendationNotFound, RecommendationChanged, InvalidOrderQuantity, adds=CHANGED)
async def change_recommendation_quantity(
    recommendation_id: UUID,
    body: QuantityIn,
    request: Request,
    identity: Identity,
    actor: Caller,
    database: Database,
) -> RecommendationOut | Response:
    """Take another quantity than the one proposed. It keeps the minimum order quantity and the lots. A transfer may
    be lowered, and not raised above `suggested_quantity`: the rest is given to other locations. `409
    recommendation_changed` adds `recommendations`, with the suggestion as it is now."""
    seen = Seen(recommendation_id, body.revision)
    try:
        changed = await service.change_quantity(database, identity.tenant, seen, body.quantity, actor=actor)
    except RecommendationChanged as refused:
        return changed_problem(refused, request)
    return RecommendationOut.of(changed)


@router.post("/recommendations:accept", response_model=DecisionOut, dependencies=[MANAGE, AS_SEEN])
@audited("recommendation.accepted")
@raises(RecommendationNotFound, RecommendationChanged, adds=CHANGED)
async def accept_recommendations(
    body: DecisionIn, request: Request, identity: Identity, actor: Caller, database: Database
) -> DecisionOut | Response:
    """Accept proposals, all or none. They wait for a release. `409 recommendation_changed` adds `recommendations`,
    those that changed since the caller read them, as they are now."""
    chosen = _seen(body.recommendations)
    return await _answer(service.accept(database, identity.tenant, chosen, actor=actor), request)


@router.post("/recommendations:reject", response_model=DecisionOut, dependencies=[MANAGE, AS_SEEN])
@audited("recommendation.rejected")
@raises(RecommendationNotFound, RecommendationChanged, adds=CHANGED)
async def reject_recommendations(
    body: RejectionIn, request: Request, identity: Identity, actor: Caller, database: Database
) -> DecisionOut | Response:
    """Reject proposals for one reason, all or none. The next calculation may propose the item-locations again. A
    refusal names what changed, as for `:accept`."""
    chosen = _seen(body.recommendations)
    return await _answer(service.reject(database, identity.tenant, chosen, body.reason, actor=actor), request)


@router.post("/recommendations:reopen", response_model=DecisionOut, dependencies=[MANAGE, AS_SEEN])
@audited("recommendation.reopened")
@raises(RecommendationNotFound, RecommendationChanged, adds=CHANGED)
async def reopen_recommendations(
    body: DecisionIn, request: Request, identity: Identity, actor: Caller, database: Database
) -> DecisionOut | Response:
    """Take back acceptances and rejections, all or none, until they are released. A refusal names what changed, as
    for `:accept`."""
    chosen = _seen(body.recommendations)
    return await _answer(service.reopen(database, identity.tenant, chosen, actor=actor), request)


@router.post("/purchase-releases", status_code=201, response_model=ReleaseMade, dependencies=[MANAGE])
@audited("purchase_release.created")
@raises(NothingToRelease, RecommendationNotFound, RecommendationChanged, adds=CHANGED)
async def create_purchase_release(
    body: ReleaseIn,
    request: Request,
    identity: Identity,
    actor: Caller,
    idempotent: Annotated[IdempotentRequest, Depends(idempotency)],
    database: Database,
) -> Response:
    """Hand accepted suggestions over to the ERP: they leave the list for good, in this release and in no other. Read
    its lines, or make a file of it. Send an `Idempotency-Key`: a repeated request then gets the same release. A
    refusal names what changed, as for `:accept`."""
    try:
        async with database.transaction(identity.tenant) as connection:

            async def create() -> Response:
                chosen = None if body.recommendations is None else _seen(body.recommendations)
                made, left = await service.release_in(connection, identity.tenant, chosen, actor=actor)
                out = ReleaseMade(**ReleaseOut.of(made).model_dump(), left=left)
                location = {"Location": f"/v1/purchase-releases/{made.id}"}
                return JSONResponse(out.model_dump(mode="json"), 201, location)

            return await idempotent.respond(connection, create)
    except RecommendationChanged as refused:
        return changed_problem(refused, request)


@router.get("/purchase-releases", dependencies=[READ])
@raises()
async def list_purchase_releases(
    identity: Identity, database: Database, page: Annotated[PageParams, Depends(page_params)]
) -> CursorPage[ReleaseOut]:
    """The newest first."""
    found, cursor = await service.list_releases(database, identity.tenant, page)
    return CursorPage(items=[ReleaseOut.of(one) for one in found], next_cursor=cursor)


@router.get("/purchase-releases/{release_id}", dependencies=[READ])
@raises(ReleaseNotFound)
async def read_purchase_release(release_id: UUID, identity: Identity, database: Database) -> ReleaseOut:
    return ReleaseOut.of(await service.get_release(database, identity.tenant, release_id))


@router.get("/purchase-releases/{release_id}/lines", dependencies=[READ])
@raises(ReleaseNotFound)
async def list_purchase_release_lines(
    release_id: UUID, identity: Identity, database: Database, page: Annotated[PageParams, Depends(page_params)]
) -> CursorPage[ReleaseLine]:
    """What to buy, by item and location. They never change."""
    found, cursor = await service.list_lines(database, identity.tenant, release_id, page)
    return CursorPage(items=[ReleaseLine.of(one) for one in found], next_cursor=cursor)


class ReplenishmentSettings(_Model):
    automatic: bool = Field(
        description="Whether a purchase calculation starts by itself after a plan is published and after newer stock "
        "balances are loaded. True until the tenant turns it off"
    )


@router.get("/inventory/replenishment-settings", dependencies=[READ])
@raises()
async def read_replenishment_settings(identity: Identity, database: Database) -> ReplenishmentSettings:
    """Whether purchase calculations start by themselves."""
    return ReplenishmentSettings(automatic=await automatic.is_automatic(database, identity.tenant))


@router.put("/inventory/replenishment-settings", dependencies=[MANAGE])
@audited("replenishment_settings.changed")
@raises()
async def save_replenishment_settings(
    body: ReplenishmentSettings, identity: Identity, actor: Caller, database: Database
) -> ReplenishmentSettings:
    """Turn automatic purchase calculations on or off. A calculation starts 10 minutes after the last event, not while
    somebody decides on suggestions, and only when the plan or the balances are new. Off, one starts only when somebody
    asks, and one that runs goes on. Turned on again, it catches up with what happened meanwhile."""
    await automatic.set_automatic(database, identity.tenant, body.automatic, actor=actor)
    return body


@raises(ReleaseNotFound)
def exported_release(database: Database) -> Callable[[TenantContext, UUID], Awaitable[None]]:
    """Whether the tenant has a release, for the forecasting module's route, which has the exports."""

    async def find(context: TenantContext, release_id: UUID) -> None:
        await service.get_release(database, context, release_id)

    return find
