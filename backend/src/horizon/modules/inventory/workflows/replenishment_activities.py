"""The activities of `ReplenishmentWorkflow`, bound to a worker's clients."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from temporalio import activity
from temporalio.exceptions import ApplicationError

from horizon.core.auditing import audited
from horizon.core.clickhouse import RETRYABLE, ClickHouseError, Serving
from horizon.core.errors import HorizonError
from horizon.core.http.errors import ServingBusy
from horizon.core.tenancy import TenantContext, current_tenant
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.projection_queue import heartbeats
from horizon.modules.audit.api import Actor
from horizon.modules.inventory.application.calculate import calculate, fail
from horizon.modules.inventory.workflows.replenishment import CALCULATE, FAIL, ReplenishmentFailed, ReplenishmentInput

_BUSY = RETRYABLE | {241}  # and a server that is short of memory for now


def _tenant() -> TenantContext:
    context = current_tenant()  # bound by the worker's interceptor from the verified grant
    if context is None:
        raise ApplicationError("no tenant context: activities run behind TenantGrantInterceptor", non_retryable=True)
    return context


def _actor() -> Actor:
    return Actor.system(activity.info().workflow_id or "unknown")


class ReplenishmentActivities:
    def __init__(self, unit_of_work: UnitOfWork, serving: Serving) -> None:
        self._unit_of_work = unit_of_work
        self._serving = serving

    @activity.defn(name=CALCULATE)
    @audited("replenishment_calculation.completed")
    async def calculate(self, arg: ReplenishmentInput) -> None:
        try:
            async with heartbeats():
                await calculate(
                    self._unit_of_work,
                    self._serving,
                    _tenant(),
                    UUID(arg.calculation_id),
                    today=datetime.now(UTC).date(),
                    actor=_actor(),
                    beat=activity.heartbeat,
                )
        except ClickHouseError as error:
            raise ApplicationError(str(error), type="clickhouse", non_retryable=error.code not in _BUSY) from None
        except ServingBusy as error:
            raise ApplicationError(str(error), type=error.code) from None
        except HorizonError as error:  # asking again cannot change it
            raise ApplicationError(str(error), type=str(error.code), non_retryable=True) from None

    @activity.defn(name=FAIL)
    @audited("replenishment_calculation.failed")
    async def fail(self, arg: ReplenishmentFailed) -> None:
        await fail(self._unit_of_work, _tenant(), UUID(arg.calculation_id), arg.error_code, actor=_actor())
