"""The activity of `PlanGridLoadWorkflow`, bound to a worker's clients."""

from __future__ import annotations

from uuid import UUID

from temporalio import activity
from temporalio.exceptions import ApplicationError

from horizon.core.auditing import not_audited
from horizon.core.clickhouse import RETRYABLE, ClickHouse, ClickHouseError, TenantIdentities
from horizon.core.errors import HorizonError
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import current_tenant
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.projection_queue import heartbeats
from horizon.modules.planning.application.grid_load import LoadRun, load_grid
from horizon.modules.planning.workflows.grid_load import GRID_LOAD, GridLoadInput


class GridActivities:
    def __init__(
        self,
        unit_of_work: UnitOfWork,
        storage: ObjectStorage,
        clickhouse: ClickHouse,
        identities: TenantIdentities,
        load_run: LoadRun,
    ) -> None:
        self._unit_of_work = unit_of_work
        self._storage = storage
        self._clickhouse = clickhouse
        self._identities = identities
        self._load_run = load_run

    @activity.defn(name=GRID_LOAD)
    @not_audited("copies a run's results and hierarchy versions, which their own events record, into the serving store")
    async def load(self, arg: GridLoadInput) -> None:
        context = current_tenant()  # bound by the worker's interceptor from the verified grant
        if context is None:
            raise ApplicationError(
                "no tenant context: activities run behind TenantGrantInterceptor", non_retryable=True
            )
        try:
            async with heartbeats():
                await load_grid(
                    self._unit_of_work,
                    self._storage,
                    self._clickhouse,
                    self._identities,
                    context,
                    UUID(arg.plan_version_id),
                    load_run=self._load_run,
                    beat=activity.heartbeat,
                )
        except ClickHouseError as error:  # busy, or the tenant's earlier load still runs: tried again
            raise ApplicationError(str(error), type="clickhouse", non_retryable=error.code not in RETRYABLE) from None
        except HorizonError as error:  # asking again cannot change it
            raise ApplicationError(str(error), type=error.code, non_retryable=True) from None
