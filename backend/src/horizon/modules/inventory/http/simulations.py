"""The routes of policy simulations (issue #128, 06-inventory-optimization §7, 09-api-design §4). Keep handlers thin.

`inventory_policies.manage`, the supply planner, asks for one; any role reads it. The route that starts one needs the
forecasting module's `completed_run`, which the entrypoint passes in."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from datetime import datetime
from typing import Annotated, Any, Literal, cast
from uuid import UUID

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from horizon.core.auditing import audited
from horizon.core.canonical.contracts import MAX_DAYS
from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.errors import WorkflowsUnavailable
from horizon.core.http.idempotency import IdempotentRequest, idempotency
from horizon.core.http.identity import Identity
from horizon.core.http.pagination import CursorPage, PageParams, page_params
from horizon.core.http.permissions import require_permission
from horizon.core.http.rate_limits import cost
from horizon.core.http.resources import Database, Workflows
from horizon.core.permissions import Permission
from horizon.core.tenancy import TenantContext
from horizon.modules.audit.api import Caller
from horizon.modules.inventory.application import simulations as service
from horizon.modules.inventory.domain.errors import InvalidSimulation, SimulationNotFound, SimulationRunning
from horizon.modules.inventory.domain.simulations import (
    MAX_CHANGES,
    MAX_ITEM_LOCATIONS,
    GroupResult,
    PolicyChange,
    PolicyResult,
    Scope,
    Simulation,
    SimulationStatus,
    SimulationSummary,
)
from horizon.modules.inventory.workflows.simulation_starter import start_simulation

type CheckRun = Callable[[TenantContext, UUID], Awaitable[None]]
Segment = Literal["AX", "AY", "AZ", "BX", "BY", "BZ", "CX", "CY", "CZ"]
Level = Annotated[float, Field(gt=0, lt=1, allow_inf_nan=False)]
Days = Annotated[float, Field(ge=0, le=MAX_DAYS, allow_inf_nan=False)]
Code = Annotated[str, Field(min_length=1, max_length=256)]

router = api_router(tags=["inventory"])


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SimulationScope(_Model):
    """The item-locations of the run that fit all that is given; without anything, all of them."""

    segments: list[Segment] = Field(default_factory=list, max_length=9)
    location_code: Code | None = None
    item_code: Code | None = None


class SimulatedPolicy(_Model):
    """A policy, as what it changes in the current one. At least one value is given, and it counts for every
    item-location of the scope. What is left out stays as the run has it."""

    name: Annotated[str, Field(min_length=1, max_length=60)] = Field(description="Any but `current`, and not twice")
    service_levels: dict[Segment, Level] = Field(
        default_factory=dict, description="Cycle service levels by segment, 0 to 1"
    )
    lead_time_days: Days | None = None
    lead_time_deviation_days: Days | None = None
    review_days: Days | None = Field(default=None, description="0 for orders on any day")


class SimulationIn(_Model):
    run_id: UUID = Field(description="A completed forecast run, whose history and inventory policies are used")
    policies: list[SimulatedPolicy] = Field(
        min_length=1, max_length=MAX_CHANGES, description="Compared with the current policy, which is always there"
    )
    scope: SimulationScope = Field(default_factory=SimulationScope)


class PolicyDifference(_Model):
    """A policy less the current one."""

    cycle_service_level: float | None
    fill_rate: float | None
    average_inventory_value: float | None
    orders: int
    stockout_days: int


class PolicyResultOut(_Model):
    name: str
    cycle_service_level: float | None = Field(
        description="Share of the cycles between two receipts without demand left waiting, which is what a service "
        "level asks for. Null without a receipt"
    )
    fill_rate: float | None = Field(description="Share of the demand, at unit cost, that was served on its day")
    average_inventory_value: float | None = Field(
        description="Stock at the end of each day at unit cost, on average, in the tenant's currency"
    )
    average_inventory_quantity: float | None = Field(
        description="In the item's unit, when the group is one item-location; units of different items do not add up"
    )
    orders: int
    stockout_days: int = Field(description="Days that ended with demand waiting, added up over the item-locations")
    against_current: PolicyDifference | None = Field(description="Null for the current policy")


class SimulationGroup(_Model):
    segment: Segment | None = Field(description="Null for all of the item-locations")
    item_locations: int
    unpriced: int = Field(
        description="Item-locations without a unit cost in master data: not in `fill_rate`, nor in the value"
    )
    policies: list[PolicyResultOut] = Field(description="`current` first, then the others in the order asked")

    @classmethod
    def of(cls, group: GroupResult) -> SimulationGroup:
        current = group.policies[0]
        return cls(
            segment=cast("Segment | None", group.segment),
            item_locations=group.item_locations,
            unpriced=group.unpriced,
            policies=[_result(one, None if one is current else current) for one in group.policies],
        )


class SimulationSummaryOut(_Model):
    """A simulation without its results: read it by its `id` for them."""

    id: UUID
    run_id: UUID
    scope: SimulationScope
    policies: list[SimulatedPolicy]
    status: SimulationStatus
    error_code: str | None = Field(
        description="Why it failed: `simulation_too_large` (over "
        f"{MAX_ITEM_LOCATIONS:,} item-locations: narrow the scope), `run_without_inventory_policies`, "
        "`run_not_found`, or `simulation_failed` for anything else"
    )
    created_at: datetime
    created_by: str
    finished_at: datetime | None

    @classmethod
    def of(cls, one: SimulationSummary) -> SimulationSummaryOut:
        return cls(**_asked(one))


class SimulationOut(SimulationSummaryOut):
    """Every policy is replayed on the same item-locations and the same demand, so the results compare. They do not
    promise a service level: the replay forecasts more simply than a run does."""

    skipped: dict[str, int] | None = Field(
        description="The item-locations left out, by reason: `no_lead_time`, `interval_too_long` (over 365 days of "
        "lead time and review), `short_history`, `no_demand`"
    )
    results: list[SimulationGroup] | None = Field(
        description="All the item-locations, then each segment that has any; null until it completes"
    )

    @classmethod
    def told(cls, one: Simulation) -> SimulationOut:
        return cls(
            **_asked(one),
            skipped=one.skipped,
            results=None if one.groups is None else [SimulationGroup.of(group) for group in one.groups],
        )


def _asked(one: SimulationSummary) -> dict[str, Any]:
    return {
        "id": one.id,
        "run_id": one.run_id,
        "scope": SimulationScope.model_validate({**asdict(one.scope), "segments": list(one.scope.segments)}),
        "policies": [SimulatedPolicy.model_validate(asdict(change)) for change in one.changes],
        "status": one.status,
        "error_code": one.error_code,
        "created_at": one.created_at,
        "created_by": one.created_by,
        "finished_at": one.finished_at,
    }


def _result(one: PolicyResult, current: PolicyResult | None) -> PolicyResultOut:
    against = None
    if current is not None:
        against = PolicyDifference(
            cycle_service_level=_less(one.cycle_service_level, current.cycle_service_level),
            fill_rate=_less(one.fill_rate, current.fill_rate),
            average_inventory_value=_less(one.average_inventory_value, current.average_inventory_value),
            orders=one.orders - current.orders,
            stockout_days=one.stockout_days - current.stockout_days,
        )
    return PolicyResultOut(
        name=one.name,
        cycle_service_level=one.cycle_service_level,
        fill_rate=one.fill_rate,
        average_inventory_value=one.average_inventory_value,
        average_inventory_quantity=one.average_inventory_quantity,
        orders=one.orders,
        stockout_days=one.stockout_days,
        against_current=against,
    )


def _less(value: float | None, other: float | None) -> float | None:
    return None if value is None or other is None else value - other


def _change(policy: SimulatedPolicy) -> PolicyChange:
    return PolicyChange(
        policy.name,
        {str(segment): level for segment, level in policy.service_levels.items()},
        policy.lead_time_days,
        policy.lead_time_deviation_days,
        policy.review_days,
    )


def simulations_router(completed_run: Callable[..., CheckRun]) -> APIRouter:
    """The route that asks for a simulation. `completed_run` is the forecasting module's dependency."""
    simulations = api_router(tags=["inventory"])

    @simulations.post(
        "/policy-simulations",
        status_code=202,
        response_model=SimulationOut,
        dependencies=[Depends(require_permission(Permission.INVENTORY_POLICIES_MANAGE))],
        openapi_extra=cost(10),
    )
    @audited("policy_simulation.requested")
    @raises(InvalidSimulation, SimulationRunning, WorkflowsUnavailable)
    async def request_policy_simulation(
        body: SimulationIn,
        identity: Identity,
        actor: Caller,
        idempotent: Annotated[IdempotentRequest, Depends(idempotency)],
        database: Database,
        workflows: Workflows,
        check_run: CheckRun = Depends(completed_run),  # noqa: B008 - an argument, so not in the annotation
    ) -> Response:
        """Replay the last 52 weeks of a run's demand under its inventory policies and under others, in the background,
        to compare them before one is saved. It changes no policy. One runs at a time: `409 simulation_running`, which
        also starts that one again if it was lost."""
        context: TenantContext = identity.tenant
        changes = [_change(policy) for policy in body.policies]
        scope = Scope(tuple(dict.fromkeys(body.scope.segments)), body.scope.location_code, body.scope.item_code)
        await check_run(context, body.run_id)
        try:
            async with database.transaction(context) as connection:

                async def create() -> Response:
                    made = await service.request_simulation_in(
                        connection, context, body.run_id, scope, changes, actor=actor
                    )
                    location = {"Location": f"/v1/policy-simulations/{made.id}"}
                    return JSONResponse(SimulationOut.told(made).model_dump(mode="json"), 202, location)

                response = await idempotent.respond(connection, create)
        except SimulationRunning:
            if (lost := await service.running(database, context)) is not None:
                await start_simulation(workflows, context, lost)
            raise
        if response.status_code == 202:  # after the commit: the worker finds the row. A replay asks for it again.
            await start_simulation(workflows, context, UUID(json.loads(bytes(response.body))["id"]))
        return response

    return simulations


@router.get("/policy-simulations", dependencies=[Depends(require_permission(Permission.DATA_READ))])
@raises()
async def list_policy_simulations(
    identity: Identity, database: Database, page: Annotated[PageParams, Depends(page_params)]
) -> CursorPage[SimulationSummaryOut]:
    """The newest first, without their results."""
    found, cursor = await service.list_simulations(database, identity.tenant, page)
    return CursorPage(items=[SimulationSummaryOut.of(one) for one in found], next_cursor=cursor)


@router.get("/policy-simulations/{simulation_id}", dependencies=[Depends(require_permission(Permission.DATA_READ))])
@raises(SimulationNotFound)
async def read_policy_simulation(simulation_id: UUID, identity: Identity, database: Database) -> SimulationOut:
    """The policies side by side once it is `completed`, in all and by segment."""
    return SimulationOut.told(await service.get_simulation(database, identity.tenant, simulation_id))
