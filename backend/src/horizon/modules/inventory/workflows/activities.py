"""The step the inventory module adds to a forecast run. `ForecastRunWorkflow` calls it by name on the compute queue,
whose workers hold a tenant's panel one at a time."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from temporalio import activity
from temporalio.exceptions import ApplicationError

from horizon.core.auditing import not_audited
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import current_tenant
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.conventions import TenantScoped
from horizon.core.workflows.projection_queue import heartbeats
from horizon.modules.forecasting import api as forecasting
from horizon.modules.inventory.application.segments import segment_run


@dataclass(frozen=True, kw_only=True)
class SegmentInput(TenantScoped):
    run_id: str


class InventoryActivities:
    def __init__(self, unit_of_work: UnitOfWork, storage: ObjectStorage) -> None:
        self._unit_of_work = unit_of_work
        self._storage = storage

    @activity.defn(name=forecasting.SEGMENT)
    @not_audited("writes only the run's own immutable table in the lake; completion is audited")
    async def segment(self, arg: SegmentInput) -> list[str]:
        context = current_tenant()  # bound by the worker's interceptor from the verified grant
        if context is None:
            raise ApplicationError(
                "no tenant context: activities run behind TenantGrantInterceptor", non_retryable=True
            )
        try:
            async with heartbeats():
                return await segment_run(self._unit_of_work, self._storage, context, UUID(arg.run_id))
        except (forecasting.ForecastingError, forecasting.IngestionError) as error:  # asking again cannot change it
            raise ApplicationError(str(error), type=error.code, non_retryable=True) from None
