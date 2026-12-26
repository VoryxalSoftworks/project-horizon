"""The daily usage activity, on the worker's `horizon-billing` queue. The count comes from the module that owns
what is counted: the worker wires in forecasting's active series count (`horizon.entrypoints.worker`)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime

from temporalio import activity
from temporalio.exceptions import ApplicationError

from horizon.core.auditing import audited
from horizon.core.clickhouse import RETRYABLE, ClickHouseError
from horizon.core.errors import HorizonError
from horizon.core.tenancy import TenantContext, current_tenant
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor
from horizon.modules.billing.application.usage import expire_usage, record_daily_usage
from horizon.modules.billing.domain.usage import Meter
from horizon.modules.billing.workflows.daily_usage import EXPIRE, RECORD, UsageInput

type CountActiveSeries = Callable[[TenantContext, date], Awaitable[int]]


def _tenant() -> TenantContext:
    context = current_tenant()  # bound by the worker's interceptor from the verified grant
    if context is None:
        raise ApplicationError("no tenant context: activities run behind TenantGrantInterceptor", non_retryable=True)
    return context


class UsageActivities:
    def __init__(self, unit_of_work: UnitOfWork, active_series: CountActiveSeries | None) -> None:
        self._unit_of_work = unit_of_work
        self._active_series = active_series

    @activity.defn(name=RECORD)
    @audited("usage.limit_warning")
    async def record(self, arg: UsageInput) -> int:
        """Count the tenant's active series on the day and record it; the day's record, which a repeat keeps."""
        if self._active_series is None:
            raise ApplicationError("active series are counted in ClickHouse; set HORIZON_CH_*", non_retryable=True)
        context, day = _tenant(), date.fromisoformat(arg.day)
        try:
            counted = await self._active_series(context, day)
        except HorizonError as error:  # asking again cannot change it
            raise ApplicationError(str(error), type=error.code, non_retryable=True) from None
        except ClickHouseError as error:
            raise ApplicationError(str(error), type="clickhouse", non_retryable=error.code not in RETRYABLE) from None
        recorded = await record_daily_usage(
            self._unit_of_work,
            context,
            Meter.ACTIVE_SERIES,
            day,
            counted,
            actor=Actor.system(activity.info().workflow_id or "unknown"),
        )
        return recorded.quantity

    @activity.defn(name=EXPIRE)
    @audited("usage.expired")
    async def expire(self, arg: UsageInput) -> int:
        """Delete the tenant's usage of the months that ended 5 years ago; how many days went."""
        actor = Actor.system(activity.info().workflow_id or "unknown")
        days, _ = await expire_usage(self._unit_of_work, _tenant(), clock=datetime.now(UTC), actor=actor)
        return days
