"""Usage, plans and limits (pricing-and-packaging §2–§5, 08-multi-tenancy-and-security §9).

A meter is counted once a day per tenant and the day's record never changes. What a plan's limit is compared with
is the month's peak: the largest daily record of the calendar month (UTC). Limits are soft unless their meter is
declared hard: a soft meter warns at 80 % and at 100 % and never blocks; a hard meter warns the same way and blocks
only past its limit, so it always warns first.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum

from horizon.modules.billing.domain.errors import BillingError


class Meter(StrEnum):
    ACTIVE_SERIES = "active_series"


# Meters whose limit blocks past 100 % (pricing §5: copilot questions, new connectors). None is metered yet; they
# join this set when they are. Active series never blocks: it never stops a forecast.
HARD_METERS: frozenset[Meter] = frozenset()

WARNING_AT = 80  # percent of a limit
THRESHOLDS = (WARNING_AT, 100)  # each raises one warning a month

DAILY_KIND = "daily-usage"  # its rows in core.due_work: one per tenant
DAILY_ITEM = "all"  # the item of a tenant's row: a tenant has one daily usage job
DAILY_AT = time(3, 0)  # UTC: the day before is over everywhere in Brazil (UTC-2 to UTC-5)


@dataclass(frozen=True, slots=True)
class Plan:
    name: str
    limits: Mapping[Meter, int]


# The pricing §3 hypothesis. A subscription may set a negotiated active series limit (Enterprise).
PLANS: Mapping[str, Plan] = {
    plan.name: plan
    for plan in (
        Plan("essencial", {Meter.ACTIVE_SERIES: 5_000}),
        Plan("profissional", {Meter.ACTIVE_SERIES: 50_000}),
        Plan("enterprise", {Meter.ACTIVE_SERIES: 250_000}),
    )
}


# How long a contract may keep frozen plans; the database refuses anything else (migration c5a8e1f4d729).
FROZEN_PLAN_YEARS = range(2, 101)


class LimitState(StrEnum):
    OK = "ok"
    WARNING = "warning"  # at least 80 % of the limit
    LIMIT_REACHED = "limit_reached"  # at least 100 %: admins are warned, nothing stops
    BLOCKED = "blocked"  # a hard meter at its limit: the next use is refused


class InvalidPlan(BillingError):
    code = "invalid_plan"
    status = 422
    title = "Invalid plan"


@dataclass(frozen=True, slots=True)
class Subscription:
    plan: str
    active_series_limit: int | None  # negotiated; None: the plan's
    since: datetime
    frozen_plan_years: int | None = None  # what the contract says; None: the plan's period (02-data-platform §6)

    def limit(self, meter: Meter) -> int:
        if meter is Meter.ACTIVE_SERIES and self.active_series_limit is not None:
            return self.active_series_limit
        return PLANS[self.plan].limits[meter]


@dataclass(frozen=True, slots=True)
class UsageWarning:
    threshold: int  # percent of the limit
    quantity: int  # the day's record that reached it
    limit: int
    raised_at: datetime


def check_plan(plan: str, active_series_limit: int | None, frozen_plan_years: int | None = None) -> None:
    if plan not in PLANS:
        raise InvalidPlan(f"a plan is one of {sorted(PLANS)}")
    if active_series_limit is not None and active_series_limit < 1:
        raise InvalidPlan("a negotiated active series limit is positive")
    if frozen_plan_years is not None and frozen_plan_years not in FROZEN_PLAN_YEARS:
        raise InvalidPlan("a contract keeps frozen plans for 2 to 100 years")


def check_limit(meter: Meter, usage: int, limit: int | None) -> LimitState:
    """Where `usage` stands against `limit` (None: no plan, nothing to compare)."""
    if limit is None:
        return LimitState.OK
    if usage >= limit:
        return LimitState.BLOCKED if meter in HARD_METERS else LimitState.LIMIT_REACHED
    if usage * 100 >= limit * WARNING_AT:
        return LimitState.WARNING
    return LimitState.OK


def thresholds_reached(usage: int, limit: int) -> tuple[int, ...]:
    """The warning thresholds (percent) that `usage` has reached."""
    return tuple(threshold for threshold in THRESHOLDS if usage * 100 >= limit * threshold)


def monthly_peak(quantities: Iterable[int]) -> int | None:
    return max(quantities, default=None)


def month_start(day: date) -> date:
    return day.replace(day=1)


def next_month(month: date) -> date:
    return date(month.year + month.month // 12, month.month % 12 + 1, 1)


def metered_day(due_at: datetime) -> date:
    """The day a daily start due at `due_at` counts: the UTC day that ended before it."""
    return due_at.astimezone(UTC).date() - timedelta(days=1)


def next_daily_start(after: datetime) -> datetime:
    """The first daily start strictly after `after`. A scheduler that was down starts one, for the day before it:
    a past day cannot be counted again, because usage is what holds on the day it is counted."""
    candidate = datetime.combine(after.astimezone(UTC).date(), DAILY_AT, tzinfo=UTC)
    return candidate if candidate > after else candidate + timedelta(days=1)
