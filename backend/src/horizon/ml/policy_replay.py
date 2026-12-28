"""Inventory policies replayed over recorded demand (06-inventory-optimization §7, issue #128).

A policy is a lead time, its deviation, a review period and a service level per item-location. The replay runs the last
52 weeks (12 months of monthly data) day by day under each policy, and measures the service and the stock it would have
given.

**A day**, in this order, so that an order has to last the lead time and the review period, as the levels assume:

1. the orders due arrive, and serve the demand that waits first;
2. on a review day, an order brings the position (on hand, less the demand that waits, plus on order) up to the level;
3. the day's demand is served, and what is not waits;
4. the stock left is counted.

**No look into the future.** The levels are worked out again every `REFRESH` periods, from the periods that had ended by
then: TSB forecasts each item-location, and `safety_stock.levels`, the function that gives a run its levels, makes them.
The errors of two periods are taken as independent, since only a backtest measures what they share.

**Reproducible.** A lead time that varies is drawn by the item-location's key and the day of the order. So every policy
meets the same delays, and an item-location has the same numbers whatever else is replayed with it.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace

import numpy as np
import numpy.typing as npt
from scipy.special import gammaincinv

from horizon.core.canonical.contracts import Bucket
from horizon.ml.challengers import tsb
from horizon.ml.classification import INTERMITTENT, LUMPY, classify
from horizon.ml.metrics import Matrix
from horizon.ml.panel import MISSING, OBSERVED, SEASON_LENGTH, Panel, periods_after
from horizon.ml.safety_stock import Correlation, Demand, Terms, levels, steady_levels

METHOD = "policy-replay-1"  # changes with any change to the numbers this module gives
MEASURED: dict[Bucket, int] = {"day": 364, "week": 52, "month": 12}  # periods
REFRESH: dict[Bucket, int] = {"day": 28, "week": 4, "month": 1}  # periods between two calculations of the levels
LEARNED: dict[Bucket, int] = {"day": 182, "week": 26, "month": 6}  # periods known before the first levels
MAX_INTERVAL = 365.0  # days of lead time and review period
NO_LEAD_TIME, INTERVAL_TOO_LONG = "no_lead_time", "interval_too_long"
SHORT_HISTORY, NO_DEMAND = "short_history", "no_demand"
DECIMALS = 6  # of a quantity
_SHORT = 1e-6  # of the day's demand: less is what sums of floats are off by
_QUANTILES = (0.1, 0.5, 0.9)

Vector = npt.NDArray[np.float64]
Flags = npt.NDArray[np.bool_]
Keys = npt.NDArray[np.uint64]
Names = npt.NDArray[np.object_]
RoundUp = Callable[[Vector, Vector, Vector], Vector]  # need, minimum and lot (NaN: none) to the quantity ordered


@dataclass(frozen=True, slots=True)
class Supply:
    minimum: Vector  # the minimum order quantity of each item-location; NaN: none
    lot: Vector
    key: Keys  # what its lead times are drawn by


@dataclass(frozen=True, slots=True)
class Days:
    """The days of a replay. Day 0 is the first that any item-location is replayed on."""

    period: npt.NDArray[np.int64]  # (days,): the row of `demand` each is in
    length: Vector  # (periods,): the days of each period
    measured: int  # the first day that counts
    first: int  # the number of day 0 in the calendar, which the lead times are drawn by


@dataclass(frozen=True, slots=True)
class Outcome:
    """What one policy did, a value per item-location, over the days counted."""

    stock: Vector  # added up over the ends of the days
    days: Vector  # counted: those of periods with a record
    demand: Vector
    late: Vector  # demand not served on its day
    waiting_days: Vector  # days that ended with demand waiting
    orders: Vector
    cycles: Vector  # between two receipts; the first starts with the measured days
    served_cycles: Vector  # without demand left waiting


def first_measured(panel: Panel) -> int:
    """The period that the measured ones start with; negative for a history that is shorter than they are."""
    return len(panel.periods) - MEASURED[panel.bucket]


def excluded(panel: Panel, demand: Matrix, policies: Sequence[Terms]) -> Names:
    """Why each item-location of `panel` cannot be replayed, or None. All the policies are replayed on the same ones, so
    one that a single policy cannot plan is out for all."""
    policies = _by_day(policies)
    interval = _longest(policies)
    start = first_measured(panel)
    observed = (panel.state == OBSERVED) & np.isfinite(panel.quantity)
    first_known = np.where(observed.any(axis=1), np.argmax(observed, axis=1), len(panel.periods))
    known = first_known + LEARNED[panel.bucket] <= _first_cuts(panel, np.nan_to_num(interval))
    sold = (np.nan_to_num(demand[:, max(start, 0) :]) > 0).any(axis=1)
    reason = np.full(len(demand), None, dtype=object)
    reason[~sold] = NO_DEMAND
    reason[~known | (start < 1)] = SHORT_HISTORY
    reason[interval > MAX_INTERVAL] = INTERVAL_TOO_LONG
    reason[np.isnan(interval)] = NO_LEAD_TIME
    return reason


def replay(panel: Panel, demand: Matrix, policies: Sequence[Terms], supply: Supply, round_up: RoundUp) -> list[Outcome]:
    """Every policy over the measured periods, on item-locations that `excluded` leaves in.

    `panel` is the demand as recorded, which the levels learn from. `demand` is what customers wanted, (item-locations,
    periods): the recorded quantity, and in a stockout the estimated one. Only the replayed days read it."""
    policies = _by_day(policies)
    start = first_measured(panel)
    before = np.ceil(_longest(policies))  # each item-location runs in for its own interval, the same in every policy
    cuts = _cuts(panel, float(before.max(initial=0.0)))
    first = cuts[0]
    edges = np.append(panel.periods, periods_after(panel.bucket, panel.periods[-1], 1)).astype("datetime64[D]")
    length = np.diff(edges[first:]).astype(np.int64)
    measured = int((edges[start] - edges[first]).astype(np.int64))
    days = Days(
        period=np.repeat(np.arange(len(length)), length),
        length=length.astype(np.float64),
        measured=measured,
        first=int(edges[first].astype(np.int64)),
    )
    level_of_period = np.searchsorted(np.array(cuts), np.arange(first, len(panel.periods)), side="right") - 1
    counted = panel.state[:, first:] != MISSING
    wanted = np.maximum(np.nan_to_num(demand[:, first:]), 0.0)
    return [
        run(wanted, counted, levels_then[:, level_of_period], terms, supply, days, measured - before, round_up)
        for terms, levels_then in zip(policies, _levels(panel, cuts, policies), strict=True)
    ]


def run(
    demand: Matrix,
    counted: Flags,
    order_up_to: Matrix,
    terms: Terms,
    supply: Supply,
    days: Days,
    starts: Vector,
    round_up: RoundUp,
) -> Outcome:
    """One policy, day by day. `demand`, `counted` and `order_up_to` are by period, (item-locations, periods); `starts`
    is the day each item-location starts on, with its level in stock and nothing on order."""
    count, total = len(demand), len(days.period)
    [terms] = _by_day([terms])
    review = terms.review
    hand, waiting, on_order = np.zeros(count), np.zeros(count), np.zeros(count)
    due = np.zeros((total + 1, count))  # by the day it arrives; the last row is after the replay
    short = np.zeros(count, dtype=bool)
    sums = {name: np.zeros(count) for name in Outcome.__slots__}
    for day in range(total):
        period = days.period[day]
        since = day - starts
        live, measured = since >= 0, day >= days.measured
        level = order_up_to[:, period]
        hand = np.where(since == 0, level, hand)
        if day == days.measured:
            short[:] = False

        arrived = due[day]
        hand, on_order = hand + arrived, on_order - arrived
        served = np.minimum(hand, waiting)
        hand, waiting = hand - served, waiting - served
        after = day > days.measured  # a cycle that ends as the measured days start has none of them
        if after:
            ended = arrived > 0
            sums["cycles"] += ended
            sums["served_cycles"] += ended & ~short
            short &= ~ended

        reviewed = live & (np.floor(since / review) != np.floor((since - 1) / review))
        need = np.where(reviewed, np.round(level - (hand - waiting + on_order), DECIMALS), 0.0)
        ordering = np.flatnonzero(need > 0)
        if len(ordering):
            quantity = round_up(need[ordering], supply.minimum[ordering], supply.lot[ordering])
            delay = lead_days(
                terms.lead_time[ordering],
                terms.lead_time_deviation[ordering],
                supply.key[ordering],
                days.first + day,
            )
            now = delay == 0
            arrival = np.minimum(day + delay, total)
            np.add.at(due, (arrival[~now], ordering[~now]), quantity[~now])
            on_order[ordering[~now]] += quantity[~now]
            at_once = np.zeros(count)
            at_once[ordering[now]] = quantity[now]
            hand += at_once
            served = np.minimum(hand, waiting)
            hand, waiting = hand - served, waiting - served
            if measured:
                sums["orders"][ordering] += 1
            if after:
                sums["cycles"] += at_once > 0
                sums["served_cycles"] += (at_once > 0) & ~short
                short &= ~(at_once > 0)

        wanted = np.where(live, demand[:, period] / days.length[period], 0.0)
        served = np.minimum(hand, wanted)
        late = np.where(wanted - served > _SHORT * wanted, wanted - served, 0.0)
        hand, waiting = hand - served, waiting + late
        if measured:
            counts = counted[:, period]
            short |= waiting > 0
            sums["stock"] += np.where(counts, hand, 0.0)
            sums["days"] += counts
            sums["demand"] += np.where(counts, wanted, 0.0)
            sums["late"] += np.where(counts, late, 0.0)
            sums["waiting_days"] += counts & (waiting > 0)
    return Outcome(**sums)


def lead_days(mean: Vector, deviation: Vector, key: Keys, day: int) -> npt.NDArray[np.int64]:
    """The whole days that an order of `day` takes: the lead time, a part of a day as one more; or the nearest to one
    drawn from a gamma with its deviation, so that the drawn ones are the lead time on average."""
    found = np.ceil(np.round(mean, DECIMALS))
    varies = (mean > 0) & (deviation > 0)
    if varies.any():
        shape = (mean[varies] / deviation[varies]) ** 2
        found[varies] = np.floor(gammaincinv(shape, _uniform(key[varies], day)) * mean[varies] / shape + 0.5)
    return found.astype(np.int64)


def _uniform(key: Keys, day: int) -> Vector:
    """A number above 0 and below 1 for each key, always the same for the same day (splitmix64)."""
    with np.errstate(over="ignore"):
        mixed = key + np.uint64(day + 1) * np.uint64(0x9E3779B97F4A7C15)
        mixed = (mixed ^ (mixed >> np.uint64(30))) * np.uint64(0xBF58476D1CE4E5B9)
        mixed = (mixed ^ (mixed >> np.uint64(27))) * np.uint64(0x94D049BB133111EB)
        mixed ^= mixed >> np.uint64(31)
    return np.asarray(((mixed >> np.uint64(12)).astype(np.float64) + 0.5) / 2.0**52, dtype=np.float64)


def _by_day(policies: Sequence[Terms]) -> list[Terms]:
    """The policies as the replay runs them: a review on any day is one a day, and its level lasts until the next."""
    return [replace(terms, review=np.maximum(terms.review, 1.0)) for terms in policies]


def _longest(policies: Sequence[Terms]) -> Vector:
    """The longest interval that an order has to last in any policy, in days; NaN where one has no lead time."""
    return np.asarray(np.max([terms.lead_time + terms.review for terms in policies], axis=0), dtype=np.float64)


def _cuts(panel: Panel, run_in: float) -> list[int]:
    """How many periods are known at each calculation of the levels, the oldest first. One is at the start of the
    measured periods, and the first is `run_in` days or more before it."""
    start, step = first_measured(panel), REFRESH[panel.bucket]
    earliest = start
    while earliest > 0 and (panel.periods[start] - panel.periods[earliest]).astype(np.int64) < run_in:
        earliest -= step
    return list(range(max(earliest, 0), len(panel.periods), step))


def _first_cuts(panel: Panel, run_in: Vector) -> npt.NDArray[np.int64]:
    """The first of `_cuts` for each item-location's own run-in; -1 where the history does not reach it."""
    start, step = first_measured(panel), REFRESH[panel.bucket]
    if start < 0:
        return np.full(len(run_in), -1, dtype=np.int64)
    cuts = np.arange(start, -1, -step)
    back = (panel.periods[start] - panel.periods[cuts]).astype(np.int64)
    place = np.searchsorted(back, np.ceil(run_in))
    return np.asarray(np.where(place < len(cuts), cuts[np.minimum(place, len(cuts) - 1)], -1), dtype=np.int64)


def _levels(panel: Panel, cuts: Sequence[int], policies: Sequence[Terms]) -> npt.NDArray[np.float64]:
    """The order-up-to level of each policy at each cut, (policies, item-locations, cuts), from the periods before it.
    An item-location not known at a cut has the level 0 there: it starts later.

    TSB says the same for every period ahead, so one period of its forecast is enough, and the item-locations whose
    demand is simulated take the quicker `steady_levels`."""
    count = len(panel.quantity)
    found = np.zeros((len(policies), count, len(cuts)))
    ahead = np.zeros((4, count, len(cuts)))  # the point, p10, p50 and p90
    simulated = np.zeros((count, len(cuts)), dtype=bool)
    for place, cut in enumerate(cuts):
        then = panel.until(cut)
        observed = (then.state == OBSERVED) & np.isfinite(then.quantity)
        rows = np.flatnonzero(observed.any(axis=1))
        if not len(rows):
            continue
        history = np.where(observed, np.maximum(np.nan_to_num(then.quantity), 0.0), np.nan)[rows]
        made = tsb(history, horizon=1, season_length=SEASON_LENGTH[panel.bucket], quantiles=_QUANTILES)
        ahead[0, rows, place] = made.point[:, 0]
        ahead[1:, rows, place] = made.quantiles[:, 0].T
        simulated[rows, place] = np.isin(classify(then).code[rows], (INTERMITTENT, LUMPY))
        steady = rows[~simulated[rows, place]]
        if len(steady):
            demand = _steady(ahead[:, steady, place], _lengths(panel, cut))
            for number, terms in enumerate(policies):
                found[number, steady, place] = levels(demand, _independent(len(steady)), _of(terms, steady)).order_up_to
    rows = np.flatnonzero(simulated.any(axis=1))
    if len(rows):
        every = Terms(*(np.concatenate([getattr(one, name)[rows] for one in policies]) for name in Terms.__slots__))
        for places in _same_lengths(panel, cuts):
            forecasts = np.tile(ahead[:, rows][:, :, places], (1, len(policies), 1))
            quicker = steady_levels(forecasts, _lengths(panel, cuts[places[0]]), every)
            there = simulated[np.ix_(rows, places)]
            for number, part in enumerate(np.split(quicker, len(policies))):
                block = np.ix_([number], rows, places)
                found[block] = np.where(there, part, found[block][0])
    return np.maximum(found, 0.0)


def _steady(ahead: Matrix, lengths: Vector) -> Demand:
    """A forecast (4, series) that is the same in every period, of one series per item-location."""
    count = ahead.shape[1]
    point, low, middle, high = (np.broadcast_to(part[:, None], (count, len(lengths))) for part in ahead)
    nobody = np.zeros(count, dtype=bool)
    return Demand(point, low, middle, high, group=np.arange(count), simulated=nobody, days=lengths)


def _independent(count: int) -> Correlation:
    nothing, nobody = np.zeros(count), np.full(count, None, dtype=object)
    return Correlation(nothing, nothing, nobody, nobody)


def _of(terms: Terms, rows: npt.NDArray[np.int64]) -> Terms:
    return Terms(*(getattr(terms, name)[rows] for name in Terms.__slots__))


def _same_lengths(panel: Panel, cuts: Sequence[int]) -> list[list[int]]:
    """The places of `cuts`, those with periods of the same lengths ahead together: months differ."""
    if panel.bucket != "month":
        return [list(range(len(cuts)))]
    return [[place] for place in range(len(cuts))]


def _lengths(panel: Panel, cut: int) -> Vector:
    """The days of the periods from `cut` on, as many as the longest interval allowed reaches: always the same, so that
    a level does not depend on the other item-locations."""
    shortest = {"day": 1, "week": 7, "month": 28}[panel.bucket]
    count = int(np.ceil(MAX_INTERVAL / shortest)) + 1
    starts = periods_after(panel.bucket, panel.periods[cut - 1], count + 1)
    return np.diff(starts).astype(np.float64)
