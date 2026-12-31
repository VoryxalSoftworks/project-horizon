"""What to buy now (06-inventory-optimization §6, issue #46): the numbers of a block of item-locations.

Pure arrays, one row per item-location. The policy is (R, S): an order brings the stock position up to the level that
covers the plan's demand over the lead time and the review period, at the service level. The levels are those of the run
that the plan is built on, scaled to the plan's demand from the day of the calculation on, so the shape of the
uncertainty is the run's.

Days count from the first day of the plan's first period.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import numpy.typing as npt

from horizon.modules.inventory.domain.recommendations import DECIMALS

type Floats = npt.NDArray[np.float64]
type Flags = npt.NDArray[np.bool_]
_EXACT = 1e-9
# The most that a plan above its forecast makes of the safety stock. Of an item forecast close to zero and planned at
# 100, the ratio of the two would be thousands.
MAX_SCALE = 3.0


@dataclass(frozen=True, slots=True)
class PlanDemand:
    values: Floats  # item-locations, periods
    days: Floats  # the length of each period

    def cumulative(self, until: Floats) -> Floats:
        """The demand from the first day to `until`, for each item-location its own; negative for a day before it. A
        period partly inside counts for its share. Before the first period its daily rate goes on backwards, and past
        the last one the plan's average does."""
        return self.running().until(np.arange(len(until)), until)

    def running(self) -> Running:
        """The running totals, for callers that ask for many days."""
        totals = np.concatenate((np.zeros((len(self.values), 1)), np.cumsum(self.values, axis=1)), axis=1)
        return Running(self, totals, np.concatenate(([0.0], np.cumsum(self.days))))

    def day_of(self, amount: Floats) -> Floats:
        """The first day by which the cumulative demand is `amount`; infinite when it never is."""
        ends = np.cumsum(self.days)
        totals = np.cumsum(self.values, axis=1)
        starts = np.concatenate(([0.0], ends))
        place = np.minimum((totals < amount[:, None]).sum(axis=1), len(self.days) - 1)
        row = np.arange(len(amount))
        before = totals[row, place] - self.values[row, place]
        with np.errstate(divide="ignore", invalid="ignore"):
            inside = starts[place] + (amount - before) / (self.values[row, place] / self.days[place])
            past = ends[-1] + (amount - totals[:, -1]) / (totals[:, -1] / ends[-1])
        found = np.where(amount > totals[:, -1], past, inside)
        return np.where(np.isfinite(found), found, np.inf)


@dataclass(frozen=True, slots=True)
class Running:
    plan: PlanDemand
    totals: Floats  # item-locations, the start of each period and the end of the last
    starts: Floats  # the days of these

    def until(self, row: npt.NDArray[np.int64], day: Floats) -> Floats:
        """`PlanDemand.cumulative` of the item-locations `row`, each until its own `day`."""
        last = self.starts[-1]
        place = np.clip(np.searchsorted(self.starts[1:], day, side="right"), 0, len(self.plan.days) - 1)
        rate = self.plan.values[row, place] / self.plan.days[place]
        inside = self.totals[row, place] + (day - self.starts[place]) * rate
        whole = self.totals[row, -1]
        return np.where(day > last, whole + (day - last) * whole / last, inside)


@dataclass(frozen=True, slots=True)
class Stock:
    on_hand: Floats  # NaN: the balances do not have the item-location
    allocated: Floats
    blocked: Floats
    in_transit: Floats
    on_order: Floats  # NaN: the file does not say
    ours_shown: Floats  # accepted here, and not in a balance that says what is on order
    ours_unshown: Floats  # the same where it does not say: not received yet


@dataclass(frozen=True, slots=True)
class Policy:
    lead_time: Floats  # days
    review: Floats
    expected: Floats  # the run's demand over both
    safety_stock: Floats
    minimum: Floats  # NaN: none
    lot: Floats
    since_order: Floats  # days since the last accepted purchase; infinite without one


@dataclass(frozen=True, slots=True)
class Orders:
    position: Floats
    reorder_point: Floats
    order_up_to: Floats
    need: Floats
    quantity: Floats
    stockout: Floats  # the day, infinite when the plan never uses the position up
    below_reorder_point: Flags
    proposed: Flags
    recently: Flags  # needs one, and has had one less than a review period ago


def orders(plan: PlanDemand, stock: Stock, policy: Policy, *, balance_day: float, today: float) -> Orders:
    """What each item-location needs `today`, with its balance of the start of `balance_day`."""
    count = len(plan.values)
    now = plan.cumulative(np.full(count, today))
    since_balance = now - plan.cumulative(np.full(count, balance_day))
    over_lead_time = plan.cumulative(today + policy.lead_time) - now
    over_both = plan.cumulative(today + policy.lead_time + policy.review) - now

    position = position_of(stock) - since_balance
    safety = scaled_safety_stock(policy, over_both)
    order_up_to = over_both + safety  # the run's own level is its expected demand and its safety stock
    reorder_point = over_lead_time + safety

    need = np.round(order_up_to - position, DECIMALS)
    below = position < reorder_point
    needed = need > 0  # False for NaN
    recently = needed & ~below & (policy.since_order < policy.review)
    return Orders(
        position=np.round(position, DECIMALS),
        reorder_point=np.round(reorder_point, DECIMALS),
        order_up_to=np.round(order_up_to, DECIMALS),
        need=need,
        quantity=rounded_up(need, policy.minimum, policy.lot),
        stockout=np.where(position > 0, plan.day_of(now + np.nan_to_num(position)), today),
        below_reorder_point=below,
        proposed=needed & ~recently,
        recently=recently,
    )


def position_of(stock: Stock) -> Floats:
    """On the balance's day: what can be used, what is coming, and what was accepted here."""
    told = ~np.isnan(stock.on_order)
    coming = np.where(told, np.nan_to_num(stock.on_order) + stock.ours_shown, stock.ours_unshown)
    return available(stock) + np.nan_to_num(stock.in_transit) + coming


def available(stock: Stock) -> Floats:
    return stock.on_hand - np.nan_to_num(stock.allocated) - np.nan_to_num(stock.blocked)


def scaled_safety_stock(policy: Policy, over_both: Floats) -> Floats:
    """The run's safety stock, at the plan's demand over the lead time and the review period."""
    scale = np.divide(over_both, policy.expected, out=np.ones(len(over_both)), where=policy.expected > 0)
    return policy.safety_stock * np.minimum(scale, MAX_SCALE)


def rounded_up(need: Floats, minimum: Floats, lot: Floats) -> Floats:
    """`domain.recommendations.order_quantity` of each."""
    size = np.where(np.isnan(lot), 1.0, lot)
    lots = np.maximum(need, np.nan_to_num(minimum)) / size
    return np.asarray(np.round(np.ceil(lots - _EXACT * np.maximum(1.0, lots)) * size, DECIMALS), dtype=np.float64)
