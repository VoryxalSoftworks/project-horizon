"""The activities of `PolicySimulationWorkflow`, bound to a worker's clients."""

from __future__ import annotations

from uuid import UUID

from temporalio import activity
from temporalio.exceptions import ApplicationError

from horizon.core.auditing import audited
from horizon.core.errors import HorizonError
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext, current_tenant
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.projection_queue import heartbeats
from horizon.modules.audit.api import Actor
from horizon.modules.inventory.application.simulate import fail, simulate
from horizon.modules.inventory.workflows.simulation import FAIL, SIMULATE, SimulationFailed, SimulationInput


def _tenant() -> TenantContext:
    context = current_tenant()  # bound by the worker's interceptor from the verified grant
    if context is None:
        raise ApplicationError("no tenant context: activities run behind TenantGrantInterceptor", non_retryable=True)
    return context


def _actor() -> Actor:
    return Actor.system(activity.info().workflow_id or "unknown")


class SimulationActivities:
    def __init__(self, unit_of_work: UnitOfWork, storage: ObjectStorage) -> None:
        self._unit_of_work = unit_of_work
        self._storage = storage

    @activity.defn(name=SIMULATE)
    @audited("policy_simulation.completed")
    async def run(self, arg: SimulationInput) -> None:
        try:
            async with heartbeats():
                await simulate(self._unit_of_work, self._storage, _tenant(), UUID(arg.simulation_id), actor=_actor())
        except HorizonError as error:  # asking again cannot change it
            raise ApplicationError(str(error), type=str(error.code), non_retryable=True) from None

    @activity.defn(name=FAIL)
    @audited("policy_simulation.failed")
    async def fail(self, arg: SimulationFailed) -> None:
        await fail(self._unit_of_work, _tenant(), UUID(arg.simulation_id), arg.error_code, actor=_actor())
