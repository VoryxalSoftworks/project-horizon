"""A month's invoice, from the plan's changes and the metered peak (pricing-and-packaging §3 and §7, issue #572).

- The fee is the plan's of each day. A larger plan counts from its day, a smaller one from the next month, so within a
  month the plan only grows. The plan of a day is the one it ended with (UTC, as usage), so a change that is put right
  on the same day costs nothing.
- Active series are charged by the month's peak, above the largest limit of the month, in started blocks.
- Planner seats are charged when they were sold beyond the plan's, by day like the plan. Planners above the limit only
  raise a warning.
- What cannot be calculated is held with its reason, whole: no line and no total.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from itertools import groupby

from horizon.modules.billing.domain.errors import BillingError
from horizon.modules.billing.domain.prices import LIST_PRICES, SERIES_BLOCK, Terms
from horizon.modules.billing.domain.usage import PLANS, Meter, month_start, next_month

INVOICE_KIND = "monthly-invoice"  # its rows in core.due_work: one per tenant with terms
INVOICE_ITEM = "all"
# UTC. The day before is counted from 03:00, for at most two and a half hours (billing.workflows.daily_usage).
INVOICE_AT = time(9, 0)
MAX_MONTHS = 12  # invoiced in one run, and as many held ones looked at again

_RANK = {plan: rank for rank, plan in enumerate(LIST_PRICES)}


# The plan of a tenant before its history began, in the migration that made the history (d4f8a1c36b72).
UNKNOWN_PLAN = "unknown"


class InvoiceStatus(StrEnum):
    ISSUED = "issued"  # never changes again
    NEEDS_REVIEW = "needs_review"  # no amount yet: a person has to look


class ReviewReason(StrEnum):
    PLAN_MISSING = "plan_missing"  # no plan in the month, or none known at its start
    USAGE_NOT_COUNTED = "usage_not_counted"  # no day of the month has a count of active series
    PLAN_PRICE_MISSING = "plan_price_missing"
    SERIES_PRICE_MISSING = "series_price_missing"
    SEAT_PRICE_MISSING = "seat_price_missing"


class LineKind(StrEnum):
    PLAN_FEE = "plan_fee"
    EXTRA_SERIES = "extra_series"  # the quantity is blocks
    EXTRA_SEATS = "extra_seats"


class InvoiceNotFound(BillingError):
    code = "invoice_not_found"
    status = 404
    title = "Invoice not found"


@dataclass(frozen=True, slots=True)
class PlanState:
    """The plan and the limits since `changed_at`."""

    changed_at: datetime
    plan: str
    active_series_limit: int | None = None  # None: the plan's
    planner_seats_limit: int | None = None  # with the extra seats sold; None: the plan's


@dataclass(frozen=True, slots=True)
class Line:
    kind: LineKind
    plan: str
    first_day: date
    last_day: date
    quantity: int
    unit_price: int  # of a whole month, in centavos
    amount: int


@dataclass(frozen=True, slots=True)
class Calculation:
    """An issued month has a total and no reason; a held one has a reason, no total and no line."""

    month: date
    reason: ReviewReason | None
    lines: tuple[Line, ...] = ()
    plan: str | None = None  # at the month's end
    series_peak: int | None = None
    series_limit: int | None = None
    seats_limit: int | None = None

    @property
    def total(self) -> int | None:
        return None if self.reason is not None else sum(line.amount for line in self.lines)


@dataclass(frozen=True, slots=True)
class _Day:
    day: date
    plan: str
    seats: int  # the seats limit in force

    @property
    def extra_seats(self) -> int:
        return max(0, self.seats - _included(self.plan, Meter.PLANNER_SEATS))


def _included(plan: str, meter: Meter) -> int:
    return PLANS[plan].limits[meter] if plan in PLANS else 0


def _limit(state: PlanState, meter: Meter) -> int:
    own = state.active_series_limit if meter is Meter.ACTIVE_SERIES else state.planner_seats_limit
    return _included(state.plan, meter) if own is None else own


def _rank(plan: str) -> int:
    return _RANK.get(plan, -1)


def _days(month: date, changes: Sequence[PlanState]) -> tuple[list[_Day], int]:
    """Each day of the month from the first that has a plan, with the plan charged on it, and the largest limit of
    active series among the plans that the days ended with."""
    ordered = sorted(changes, key=lambda change: change.changed_at)
    days: list[_Day] = []
    series_limit = 0
    held = [change for change in ordered if change.changed_at.astimezone(UTC).date() < month]
    ended_with = held[-1] if held else None
    charged = None if ended_with is None else (ended_with.plan, _limit(ended_with, Meter.PLANNER_SEATS))
    if ended_with is not None:
        series_limit = _limit(ended_with, Meter.ACTIVE_SERIES)
    day = month
    while day < next_month(month):
        today = [change for change in ordered if change.changed_at.astimezone(UTC).date() == day]
        if today:
            now = today[-1]
            seats = _limit(now, Meter.PLANNER_SEATS)
            series_limit = max(series_limit, _limit(now, Meter.ACTIVE_SERIES))
            if charged is None or _rank(now.plan) > _rank(charged[0]):
                charged = (now.plan, seats)
            elif now.plan == charged[0]:
                charged = (now.plan, max(seats, charged[1]))
        if charged is not None:
            days.append(_Day(day, *charged))
        day += timedelta(days=1)
    return days, series_limit


def _part(price: int, quantity: int, days: int, month: date) -> int:
    """`quantity` months of `price` for `days` of the month, to the nearest centavo, a half up."""
    whole = (next_month(month) - month).days
    return (2 * price * quantity * days + whole) // (2 * whole)


def calculate(month: date, changes: Sequence[PlanState], series_peak: int | None, terms: Terms) -> Calculation:
    """What the month costs. `changes` holds the last change before the month and those of the month, and may hold
    others. `series_peak` is None when no day of the month was counted."""
    days, series_limit = _days(month, changes)
    if not days or days[0].plan == UNKNOWN_PLAN:  # any plan ranks above it, so it is only ever the first
        return Calculation(month, ReviewReason.PLAN_MISSING, series_peak=series_peak)
    plan, seats_limit = days[-1].plan, days[-1].seats

    def ended(reason: ReviewReason | None, lines: Sequence[Line] = ()) -> Calculation:
        return Calculation(month, reason, tuple(lines), plan, series_peak, series_limit, seats_limit)

    if series_peak is None:
        return ended(ReviewReason.USAGE_NOT_COUNTED)
    lines: list[Line] = []
    for charged, group in groupby(days, key=lambda one: one.plan):
        found = list(group)
        fee = terms.price(charged).monthly_fee
        if fee is None:
            return ended(ReviewReason.PLAN_PRICE_MISSING)
        amount = _part(fee, 1, len(found), month)
        lines.append(Line(LineKind.PLAN_FEE, charged, found[0].day, found[-1].day, 1, fee, amount))
    blocks = -(-max(0, series_peak - series_limit) // SERIES_BLOCK)
    if blocks:
        price = terms.price(plan).extra_block
        if price is None:
            return ended(ReviewReason.SERIES_PRICE_MISSING)
        lines.append(Line(LineKind.EXTRA_SERIES, plan, month, days[-1].day, blocks, price, blocks * price))
    for (charged, seats), group in groupby(days, key=lambda one: (one.plan, one.extra_seats)):
        if not seats:
            continue
        if terms.extra_seat is None:
            return ended(ReviewReason.SEAT_PRICE_MISSING)
        found = list(group)
        amount = _part(terms.extra_seat, seats, len(found), month)
        lines.append(Line(LineKind.EXTRA_SEATS, charged, found[0].day, found[-1].day, seats, terms.extra_seat, amount))
    return ended(None, [line for line in lines if line.amount])


def months_to_invoice(terms: Terms, now: datetime) -> list[date]:
    """The months that may be invoiced at `now`, the oldest first: those that ended and whose last day had its time to
    be counted, and the last month of a customer who leaves, which does not wait for its end."""
    found = []
    month = terms.first_month
    while terms.last_month is None or month <= terms.last_month:
        over = datetime.combine(next_month(month), INVOICE_AT, tzinfo=UTC) <= now
        begun = month <= month_start(now.astimezone(UTC).date())
        if not (over or (begun and month == terms.last_month)):
            break
        found.append(month)
        month = next_month(month)
    return found


def next_invoice_start(after: datetime) -> datetime:
    """The first monthly start strictly after `after`."""
    this = datetime.combine(month_start(after.astimezone(UTC).date()), INVOICE_AT, tzinfo=UTC)
    return this if this > after else datetime.combine(next_month(this.date()), INVOICE_AT, tzinfo=UTC)
