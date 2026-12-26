"""The plan version of an export (issue #314), as a dependency of the forecasting module's route, which has the exports
(`forecasting.http.router.plan_exports_router`)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from uuid import UUID

from horizon.core.http.errors import WorkflowsUnavailable, raises
from horizon.core.http.resources import Database, WorkflowsIfAny
from horizon.core.tenancy import TenantContext
from horizon.modules.planning.application.exports import plan_to_export
from horizon.modules.planning.domain.errors import (
    AdjustmentsPending,
    GridLoadFailed,
    GridNotReady,
    PlanVersionNotFound,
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
