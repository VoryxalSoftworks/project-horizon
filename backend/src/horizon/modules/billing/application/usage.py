"""Plans, daily usage records and limit warnings (issues #113 and #319, 08-multi-tenancy-and-security §9).

The daily job (`billing.workflows.daily_usage`) counts each meter for the day that ended and records it with
`record_daily_usage`, which also raises the month's warnings. Warnings are recorded and audited
(`usage.limit_warning`), and `usage_report` returns them; delivering them to admins comes with notifications.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.schedules import enrol_due, put_due
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit import api as audit
from horizon.modules.billing.domain.usage import (
    DAILY_ITEM,
    DAILY_KIND,
    LimitState,
    Meter,
    Subscription,
    UsageWarning,
    check_limit,
    check_plan,
    month_start,
    monthly_peak,
    next_daily_start,
    next_month,
    thresholds_reached,
)
from horizon.modules.billing.infrastructure import usage_tables

SUBSCRIPTION = "subscription"  # audit target types
USAGE = "usage_meter"


@dataclass(frozen=True, slots=True)
class DailyUsage:
    day: date
    quantity: int  # the day's record: the first write of the day
    raised: tuple[int, ...]  # warning thresholds this record raised


@dataclass(frozen=True, slots=True)
class MeterUsage:
    meter: Meter
    days: Sequence[tuple[date, int]]
    peak: int | None
    limit: int | None
    state: LimitState
    warnings: Sequence[UsageWarning]


@dataclass(frozen=True, slots=True)
class UsageReport:
    month: date
    subscription: Subscription | None
    meters: Sequence[MeterUsage]


async def enroll(unit_of_work: UnitOfWork, context: TenantContext, *, now: datetime) -> datetime:
    """Make the tenant's daily usage job due at its next start, and return when. Safe to repeat."""
    due = next_daily_start(now)
    async with unit_of_work.transaction(context) as connection:
        await enrol_due(connection, context.tenant_id, DAILY_KIND, DAILY_ITEM, due)
    return due


async def set_plan(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    plan: str,
    *,
    active_series_limit: int | None,
    planner_seats_limit: int | None = None,
    frozen_plan_years: int | Literal["plan"] | None = None,
    actor: audit.Actor,
    now: datetime,
) -> Subscription:
    """Put the tenant on `plan`, with limits of its own for active series and planner seats or the plan's (None), and
    enrol it in the daily usage job. `frozen_plan_years` is how long the contract keeps frozen plans; "plan" goes back
    to the plan's period, and None keeps what is recorded, so that a change of something else never shortens it.
    Retention deletes no frozen plan for 30 days after any call."""
    years = None if frozen_plan_years == "plan" else frozen_plan_years
    check_plan(plan, active_series_limit, years, planner_seats_limit)
    async with unit_of_work.transaction(context) as connection:
        await usage_tables.lock_subscription(connection, context.tenant_id)
        if frozen_plan_years is None:
            recorded = await usage_tables.get_subscription(connection)
            years = None if recorded is None else recorded.frozen_plan_years
        subscription = await usage_tables.put_subscription(
            connection, context.tenant_id, plan, active_series_limit, planner_seats_limit, years
        )
        await put_due(connection, context.tenant_id, DAILY_KIND, DAILY_ITEM, next_daily_start(now))
        details: dict[str, str | int | None] = {
            "plan": plan,
            "active_series_limit": active_series_limit,
            "planner_seats_limit": planner_seats_limit,
            "frozen_plan_years": years,
        }
        await audit.record(
            connection, context.tenant_id, actor, "subscription.changed", target=(SUBSCRIPTION, plan), details=details
        )
    return subscription


async def get_subscription(unit_of_work: UnitOfWork, context: TenantContext) -> Subscription | None:
    async with unit_of_work.transaction(context) as connection:
        return await usage_tables.get_subscription(connection)


async def change_plan(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    plan: str,
    *,
    active_series_limit: int | None,
    planner_seats_limit: int | None,
    may_write: Callable[[AsyncConnection], Awaitable[None]],
    check_version: Callable[[Subscription | None], None],
    actor: audit.Actor,
) -> Subscription:
    """A platform admin's change of plan and limits (issue #114). Unlike `set_plan` it enrols nothing, since creating
    the tenant did, and it never changes how long the contract keeps frozen plans, which decides what is deleted.

    `may_write` raises, in the transaction of the change, when the tenant takes no more writes.
    `check_version` gets the subscription as it is, under its lock, and raises when the caller saw another. The event
    holds what the change replaced, so it can be put back. The same plan and limits change and record nothing."""
    check_plan(plan, active_series_limit, None, planner_seats_limit)
    async with unit_of_work.transaction(context) as connection:
        await usage_tables.lock_subscription(connection, context.tenant_id)
        await may_write(connection)
        before = await usage_tables.get_subscription(connection)
        check_version(before)
        wanted = (plan, active_series_limit, planner_seats_limit)
        if before is not None and wanted == (before.plan, before.active_series_limit, before.planner_seats_limit):
            return before
        years = None if before is None else before.frozen_plan_years
        subscription = await usage_tables.put_subscription(
            connection, context.tenant_id, plan, active_series_limit, planner_seats_limit, years
        )
        details: dict[str, str | int | None] = {
            "plan": plan,
            "active_series_limit": active_series_limit,
            "planner_seats_limit": planner_seats_limit,
            "frozen_plan_years": years,
            "previous_plan": None if before is None else before.plan,
            "previous_active_series_limit": None if before is None else before.active_series_limit,
            "previous_planner_seats_limit": None if before is None else before.planner_seats_limit,
        }
        await audit.record(
            connection, context.tenant_id, actor, "subscription.changed", target=(SUBSCRIPTION, plan), details=details
        )
    return subscription


async def record_daily_usage(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    meter: Meter,
    day: date,
    quantity: int,
    *,
    actor: audit.Actor,
) -> DailyUsage:
    """Record the meter's count for `day`, then raise the month's warnings it reaches. A day already recorded
    keeps its first count, and a warning already raised this month is not raised again, so a repeat changes
    nothing."""
    if quantity < 0:
        raise ValueError("a usage count is not negative")
    async with unit_of_work.transaction(context) as connection:
        kept = await usage_tables.record_day(connection, context.tenant_id, meter, day, quantity)
        subscription = await usage_tables.get_subscription(connection)
        raised: list[int] = []
        limit = None if subscription is None else subscription.limit(meter)
        if limit is not None:
            month = month_start(day)
            for threshold in thresholds_reached(kept, limit):
                if await usage_tables.raise_warning(
                    connection, context.tenant_id, meter, month, threshold, kept, limit
                ):
                    raised.append(threshold)
                    details: dict[str, str | int | None] = {
                        "meter": meter.value,
                        "month": month.isoformat(),
                        "threshold": threshold,
                        "quantity": kept,
                        "limit": limit,
                    }
                    await audit.record(
                        connection,
                        context.tenant_id,
                        actor,
                        "usage.limit_warning",
                        target=(USAGE, meter.value),
                        details=details,
                    )
    return DailyUsage(day, kept, tuple(raised))


async def expire_usage(
    unit_of_work: UnitOfWork, context: TenantContext, *, clock: datetime, actor: audit.Actor
) -> tuple[int, int, int]:
    """Delete the tenant's usage of the months that ended 5 years ago (issue #464), and its invoices that were due then;
    how many days, warnings and invoices. The rule is `billing.expire_usage` in the database, which refuses a `clock` a
    day away from its own."""
    async with unit_of_work.transaction(context) as connection:
        days, warnings, invoices = await usage_tables.expire(connection, clock)
        if days or warnings or invoices:
            details: dict[str, str | int | None] = {"days": days, "warnings": warnings, "invoices": invoices}
            target = (USAGE, str(context.tenant_id))
            await audit.record(connection, context.tenant_id, actor, "usage.expired", target=target, details=details)
    return days, warnings, invoices


async def usage_report(unit_of_work: UnitOfWork, context: TenantContext, month: date) -> UsageReport:
    """The month's daily records, peak, limit, state and warnings, per meter."""
    month = month_start(month)
    async with unit_of_work.transaction(context) as connection:
        subscription = await usage_tables.get_subscription(connection)
        meters = []
        for meter in Meter:
            days = await usage_tables.days_of(connection, meter, month, next_month(month))
            peak = monthly_peak(quantity for _, quantity in days)
            limit = None if subscription is None else subscription.limit(meter)
            meters.append(
                MeterUsage(
                    meter=meter,
                    days=days,
                    peak=peak,
                    limit=limit,
                    state=check_limit(meter, peak or 0, limit),
                    warnings=await usage_tables.warnings_of(connection, meter, month),
                )
            )
    return UsageReport(month, subscription, meters)
