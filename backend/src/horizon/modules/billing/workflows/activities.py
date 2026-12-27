"""The daily usage activities, on the worker's `horizon-billing` queue: one for each meter, so that a count that fails
stops no other. Active series are counted by the module that owns them: the worker wires in forecasting's count
(`horizon.entrypoints.worker`)."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime

from temporalio import activity
from temporalio.exceptions import ApplicationError

from horizon.core.auditing import audited
from horizon.core.clickhouse import RETRYABLE, ClickHouseError, Serving
from horizon.core.clickhouse_size import tenant_bytes
from horizon.core.errors import HorizonError
from horizon.core.lake_size import Listed, stored_bytes
from horizon.core.platform.object_storage import ObjectStorage, ObjectStorageError
from horizon.core.tenancy import TenantContext, current_tenant
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor
from horizon.modules.billing.application.usage import expire_usage, record_daily_usage
from horizon.modules.billing.domain.usage import SEAT_ROLES, Meter
from horizon.modules.billing.workflows.daily_usage import EXPIRE, RECORD, RECORD_SEATS, RECORD_STORAGE, UsageInput
from horizon.modules.tenancy import api as tenancy

type CountActiveSeries = Callable[[TenantContext, date], Awaitable[int]]

logger = logging.getLogger("horizon.billing")


def _tenant() -> TenantContext:
    context = current_tenant()  # bound by the worker's interceptor from the verified grant
    if context is None:
        raise ApplicationError("no tenant context: activities run behind TenantGrantInterceptor", non_retryable=True)
    return context


@contextmanager
def _count_errors() -> Iterator[None]:
    """A store's errors as the workflow's, without the store's own, which may name a key or a value."""
    try:
        yield
    except HorizonError as error:  # asking again cannot change it
        raise ApplicationError(str(error), type=error.code, non_retryable=True) from None
    except ClickHouseError as error:
        raise ApplicationError(str(error), type="clickhouse", non_retryable=error.code not in RETRYABLE) from None
    except ObjectStorageError as error:
        raise ApplicationError(str(error), type="object_storage") from None


class UsageActivities:
    def __init__(
        self,
        unit_of_work: UnitOfWork,
        active_series: CountActiveSeries | None,
        lake: ObjectStorage | None,
        serving: Serving | None,
    ) -> None:
        self._unit_of_work = unit_of_work
        self._active_series = active_series
        self._lake = lake
        self._serving = serving

    @activity.defn(name=RECORD)
    @audited("usage.limit_warning")
    async def record(self, arg: UsageInput) -> int:
        """Count the tenant's active series on the day and record it; the day's record, which a repeat keeps."""
        if self._active_series is None:
            raise ApplicationError("active series are counted in ClickHouse; set HORIZON_CH_*", non_retryable=True)
        with _count_errors():
            counted = await self._active_series(_tenant(), date.fromisoformat(arg.day))
        return await self._keep(Meter.ACTIVE_SERIES, arg, counted)

    @activity.defn(name=RECORD_SEATS)
    @audited("usage.limit_warning")
    async def record_seats(self, arg: UsageInput) -> int:
        """Count the members who can edit a plan now, and record them for the day; the day's record."""
        counted = await tenancy.count_active_members(self._unit_of_work, _tenant(), SEAT_ROLES)
        return await self._keep(Meter.PLANNER_SEATS, arg, counted)

    @activity.defn(name=RECORD_STORAGE)
    @audited("usage.limit_warning")
    async def record_storage(self, arg: UsageInput) -> int:
        """Add up what the tenant has now in ClickHouse and in the lake, and record it for the day; the day's record.
        Nothing is recorded unless both were counted. The listing of the lake goes on from where an attempt before
        this one stopped."""
        if self._lake is None or self._serving is None:
            raise ApplicationError("storage is counted in the lake and in ClickHouse; set both", non_retryable=True)
        context = _tenant()
        before = activity.info().heartbeat_details
        start = Listed(int(before[0]), before[1]) if len(before) == 2 else Listed()  # noqa: PLR2004 - size and place
        with _count_errors():
            served = sum((await tenant_bytes(self._serving, context)).values())
            lake = await stored_bytes(
                self._lake, context, start=start, reached=lambda at: activity.heartbeat(at.size, at.more)
            )
        logger.info("storage counted", extra={"lake_bytes": lake, "clickhouse_bytes": served})
        return await self._keep(Meter.STORAGE_BYTES, arg, lake + served)

    async def _keep(self, meter: Meter, arg: UsageInput, counted: int) -> int:
        actor = Actor.system(activity.info().workflow_id or "unknown")
        day = date.fromisoformat(arg.day)
        recorded = await record_daily_usage(self._unit_of_work, _tenant(), meter, day, counted, actor=actor)
        return recorded.quantity

    @activity.defn(name=EXPIRE)
    @audited("usage.expired")
    async def expire(self, arg: UsageInput) -> int:
        """Delete the tenant's usage of the months that ended 5 years ago; how many days went."""
        actor = Actor.system(activity.info().workflow_id or "unknown")
        days, _ = await expire_usage(self._unit_of_work, _tenant(), clock=datetime.now(UTC), actor=actor)
        return days
