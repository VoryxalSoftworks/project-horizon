"""The plan version of an export (issue #314), of a purchase calculation (issue #46) or of a copy for a supplier (issue
#145), each as a dependency of another module's route: `forecasting.http.router.plan_exports_router`,
`inventory.http.replenishment.calculations_router` and `suppliers.http.copies.copies_router`."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from uuid import UUID

from horizon.core.http.errors import WorkflowsUnavailable, raises
from horizon.core.http.resources import Database, WorkflowsIfAny
from horizon.core.tenancy import TenantContext
from horizon.modules.planning.application.exports import plan_to_export
from horizon.modules.planning.application.plan_demand import published_plan as find_published_plan
from horizon.modules.planning.application.plan_items import LastPublished, last_published
from horizon.modules.planning.domain.errors import (
    AdjustmentsPending,
    GridLoadFailed,
    GridNotReady,
    PlanVersionNotFound,
    PlanVersionWrongState,
)
from horizon.modules.planning.http.grid import starter


@raises(PlanVersionNotFound, AdjustmentsPending, GridNotReady, GridLoadFailed, WorkflowsUnavailable)
def exported_plan(
    database: Database, workflows: WorkflowsIfAny
) -> Callable[[TenantContext, UUID], Awaitable[tuple[UUID, int]]]:
    """`plan_to_export`, bound to the request's clients."""

    async def find(context: TenantContext, version_id: UUID) -> tuple[UUID, int]:
        return await plan_to_export(database, context, version_id, start_load=starter(workflows))

    return find


@raises(
    PlanVersionNotFound, PlanVersionWrongState, AdjustmentsPending, GridNotReady, GridLoadFailed, WorkflowsUnavailable
)
def published_plan(
    database: Database, workflows: WorkflowsIfAny
) -> Callable[[TenantContext, UUID], Awaitable[tuple[UUID, int]]]:
    """`plan_demand.published_plan`, bound to the request's clients. The scheduler binds it to its own."""

    async def find(context: TenantContext, version_id: UUID) -> tuple[UUID, int]:
        return await find_published_plan(database, context, version_id, start_load=starter(workflows))

    return find


@raises(AdjustmentsPending, GridNotReady, GridLoadFailed, WorkflowsUnavailable)
def last_published_plan(
    database: Database, workflows: WorkflowsIfAny
) -> Callable[[TenantContext, str], Awaitable[LastPublished | None]]:
    """`plan_items.last_published`, bound to the request's clients."""

    async def find(context: TenantContext, scope: str) -> LastPublished | None:
        return await last_published(database, context, scope, start_load=starter(workflows))

    return find
