"""What to move and what to buy in a network of locations (06-inventory-optimization §6, issue #127): the numbers of a
block of whole items.

Pure arrays, one row per item-location, days counted as in `replenishment`. An item-location with a source gets a
transfer from it, and one without a source a purchase. What the locations of a centre will ask for, until the centre's
next order arrives, is demand of the centre. So it is worked out from the last level up. Then each centre shares what
it has on hand among those that ask now, and the limits of centres and routes are applied over all items.
"""

from __future__ import annotations

import heapq
from collections.abc import Callable
from dataclasses import dataclass

import numpy as np
import numpy.typing as npt

from horizon.modules.inventory.application.replenishment import (
    Flags,
    Floats,
    PlanDemand,
    Policy,
    Stock,
    available,
    position_of,
    rounded_up,
    scaled_safety_stock,
)
from horizon.modules.inventory.domain.recommendations import DECIMALS
from horizon.modules.inventory.domain.supply_network import MAX_LEVELS

type Ints = npt.NDArray[np.int64]
NONE = -1  # no source: bought from a supplier
OUTSIDE = -2  # the source named for the item is not in the network
_EXACT = 1e-9
_LEAST = 1e-6  # of a level that shares are measured by
# What rounding leaves goes one lot at a time to the emptiest. With very unequal lots that could take a step for each
# unit: past this many for each location, what is left goes in the same order, as many lots at once as fit.
_STEPS = 10


@dataclass(frozen=True, slots=True)
class Tree:
    """Where each row stands in its item's network."""

    parent: Ints  # the row of its source; `NONE` without one
    level: Ints  # 0 without a source; -1 in a cycle, below one, or past `MAX_LEVELS`
    outside: Flags  # its source is not in the network


def tree(source: Callable[[Ints], Ints], keys: Ints, places: int) -> tuple[Ints, Tree]:
    """The rows of `keys` (item number x `places` + location number, each once) with those of the centres above them
    that are not among them, added at the end; and their places in the network. `source` gives the location number of
    the source of each key, or `NONE` or `OUTSIDE`."""
    named = source(keys)
    for _ in range(MAX_LEVELS):
        above = keys // places * places + named
        added = np.setdiff1d(above[named >= 0], keys)  # each once
        if not len(added):
            break
        keys, named = np.concatenate((keys, added)), np.concatenate((named, source(added)))
    order = np.argsort(keys, kind="stable")
    above = keys // places * places + named
    found = np.minimum(np.searchsorted(keys, above, sorter=order), len(keys) - 1)
    there = (named >= 0) & (keys[order[found]] == above)
    parent = np.where(there, order[found], NONE)
    level = np.where(named < 0, 0, -1)
    for depth in range(1, MAX_LEVELS):
        below = (level == -1) & there
        level[below & (level[parent] == depth - 1)] = depth
    return keys, Tree(parent, level, named == OUTSIDE)


@dataclass(frozen=True, slots=True)
class Centres:
    """Of each row, as a location that supplies others."""

    promised: Floats  # transfers accepted from it that its balance does not show
    own_sales: Flags  # its demand in the plan is its own, and not what it sends


@dataclass(frozen=True, slots=True)
class Supply:
    """`Orders`, of rows with and without a source. The numbers of a row without a level or a balance mean nothing."""

    position: Floats
    reorder_point: Floats
    order_up_to: Floats
    need: Floats
    requested: Floats  # `need` in whole lots; 0 where nothing is asked for now
    quantity: Floats  # what a supplier or the source gives of it
    stockout: Floats
    below_reorder_point: Flags
    recently: Flags
    known: Flags  # it has levels and a balance, and a place in the network
    source_held: Flags  # its source has a balance


def supply(
    plan: PlanDemand, stock: Stock, policy: Policy, network: Tree, centres: Centres, *, balance_day: float, today: float
) -> Supply:
    """What each row needs `today` and gets. `policy.safety_stock` is NaN for a row without levels, and 0 for a centre
    that sells nothing itself. The plan has no demand of a row that `centres.own_sales` leaves out."""
    count, parent, level = len(plan.values), network.parent, network.level
    every = np.arange(count)
    running = plan.running()
    now = running.until(every, np.full(count, today))
    since_balance = now - running.until(every, np.full(count, balance_day))

    placed = level >= 0
    computed = ~np.isnan(policy.safety_stock) & placed
    known = computed & ~np.isnan(stock.on_hand)
    span = np.where(computed, policy.lead_time + policy.review, 0.0)
    own_level = running.until(every, today + span) - now
    own_safety = np.nan_to_num(scaled_safety_stock(policy, own_level))
    own_level = own_level + own_safety
    position = position_of(stock) - since_balance - centres.promised

    # A row that is not known asks for its demand as it comes, as if its stock were at its level.
    lead, both = np.where(known, policy.lead_time, 0.0), np.where(known, span, 0.0)
    deepest = int(level.max(initial=0))
    days = _days(parent, level, lead, both, deepest)

    asked = np.zeros((count, days.shape[1]))  # by a row's locations, until its `days` and its lead time and review
    asked_in_lead_time, spread = np.zeros(count), np.zeros(count)
    supplies = np.zeros(count, dtype=bool)
    downstream = plan.values.copy() if deepest else plan.values
    safety, need, wanted = own_safety.copy(), np.zeros(count), np.zeros(count)
    order_up_to, reorder_point = np.zeros(count), np.zeros(count)
    for depth in range(deepest, -1, -1):
        rows = np.flatnonzero(level == depth)
        centre = rows[supplies[rows]]
        safety[centre] = np.sqrt(np.maximum(own_safety[centre], 0) ** 2 + spread[centre] * span[centre])
        order_up_to[rows] = running.until(rows, today + both[rows]) - now[rows] + asked[rows, 0] + safety[rows]
        reorder_point[rows] = (
            running.until(rows, today + lead[rows]) - now[rows] + asked_in_lead_time[rows] + safety[rows]
        )
        need[rows] = np.round(order_up_to[rows] - position[rows], DECIMALS)
        wanted[rows] = _in_lots(need[rows], policy, rows)
        if depth == 0:
            break
        up = parent[rows]
        for column in range(1, 2 * depth + 1):
            ahead = days[rows, column]
            total = running.until(rows, today + ahead + both[rows]) - now[rows] + asked[rows, column]
            lacking = np.round(total + safety[rows] - position[rows], DECIMALS)
            asks = np.where(known[rows], _in_lots(lacking, policy, rows), total)
            if column < 2 * depth:
                asked[:, column - 1] += np.bincount(up, asks, minlength=count)
            else:
                asked_in_lead_time += np.bincount(up, asks, minlength=count)
        supplies[up] = True
        spans = np.where(span[rows] > 0, span[rows], np.inf)
        spread += np.bincount(up, np.maximum(safety[rows], 0) ** 2 / spans, minlength=count)
        _add_rows(downstream, up, downstream[rows])

    below = known & (position < reorder_point)
    needed = known & (need > 0) & ~network.outside
    recently = needed & ~below & (policy.since_order < policy.review)
    requested = np.where(needed & ~recently, wanted, 0.0)
    held = ~np.isnan(stock.on_hand)
    moved = parent >= 0
    source_held = np.where(moved, held[parent], True)
    whole = PlanDemand(downstream, plan.days)
    after = (now if not deepest else whole.cumulative(np.full(count, today))) + np.nan_to_num(position)

    free = np.maximum(np.nan_to_num(available(stock) - since_balance - centres.promised), 0.0)
    waits = np.where(computed, span, np.nan_to_num(policy.review))
    sales = np.where(centres.own_sales, running.until(every, today + waits) - now + own_safety, 0.0)
    given = _shared(
        np.flatnonzero(moved & source_held & (requested > 0)),
        parent,
        free,
        np.maximum(sales, 0.0),
        Asking(position, order_up_to, requested, _lots(policy), _first(policy)),
    )
    return Supply(
        position=np.round(position, DECIMALS),
        reorder_point=np.round(reorder_point, DECIMALS),
        order_up_to=np.round(order_up_to, DECIMALS),
        need=need,
        requested=requested,
        quantity=np.where(moved, given, requested),
        stockout=np.where(position > 0, whole.day_of(after), today),
        below_reorder_point=below,
        recently=recently,
        known=known,
        source_held=source_held,
    )


def _days(parent: Ints, level: Ints, lead: Floats, both: Floats, deepest: int) -> Floats:
    """The days, from today, until which each row's asks are wanted: 0 first, then those of its source plus the
    source's lead time and review period, and last the source's lead time alone. Two more at each level."""
    days = np.zeros((len(parent), 1 + 2 * deepest))
    for depth in range(1, deepest + 1):
        rows = np.flatnonzero(level == depth)
        up, last = parent[rows], 2 * depth
        days[rows, 1:last] = days[up, : last - 1] + both[up, None]
        days[rows, last] = lead[up]
    return days


def _add_rows(into: Floats, up: Ints, rows: Floats) -> None:
    """Add each of `rows` to the row `up` of `into`."""
    order = np.argsort(up, kind="stable")
    to, first = np.unique(up[order], return_index=True)
    if len(to):
        into[to] += np.add.reduceat(rows[order], first, axis=0)


def _lots(policy: Policy) -> Floats:
    return np.where(np.isnan(policy.lot), 1.0, policy.lot)


def _first(policy: Policy) -> Floats:
    """The least that each may get: a lot, and the minimum in whole lots."""
    lots = _lots(policy)
    return np.maximum(lots, rounded_up(np.zeros(len(lots)), policy.minimum, policy.lot))


def _in_lots(need: Floats, policy: Policy, rows: Ints) -> Floats:
    return np.where(need > 0, rounded_up(np.maximum(need, 0), policy.minimum[rows], policy.lot[rows]), 0.0)


def _down(amount: Floats, lot: Floats, first: Floats) -> Floats:
    """In whole lots, and nothing below the least."""
    lots = amount / lot
    whole = np.round(np.floor(lots + _EXACT * np.maximum(1.0, lots)) * lot, DECIMALS)
    return np.where(whole + _EXACT * first >= first, whole, 0.0)


# ---- short stock ------------------------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class Asking:
    position: Floats
    level: Floats
    wanted: Floats
    lot: Floats
    first: Floats  # the least it may get


def _shared(rows: Ints, parent: Ints, free: Floats, sales: Floats, of: Asking) -> Floats:
    """What each of `rows` gets from its source: what it wants, or its part of what is there. `sales` is what a source
    keeps for its own customers, as one more that asks."""
    given = np.zeros(len(parent))
    given[rows] = of.wanted[rows]
    total = np.bincount(parent[rows], of.wanted[rows], minlength=len(parent))
    short = total + np.where(total > 0, sales, 0.0) > free + _EXACT
    rows = rows[short[parent[rows]]]
    if not len(rows):
        return given
    sources = np.unique(parent[rows])
    selling = sources[sales[sources] > 0]
    # Those that ask, then the sources' own customers, who have nothing of the stock before it is shared.
    group = np.concatenate((parent[rows], selling))
    has = np.concatenate((of.position[rows], np.zeros(len(selling))))
    level = np.maximum(np.concatenate((of.level[rows], sales[selling])), _LEAST)
    parts = _to_one_share(group, has, level, free[group])
    asked = slice(0, len(rows))
    lots = _down(np.minimum(parts[asked], of.wanted[rows]), of.lot[rows], of.first[rows])
    left = free.copy()
    np.subtract.at(left, group, np.concatenate((lots, parts[len(rows) :])))
    given[rows] = lots
    _hand_out(rows, parent, given, left, level[asked], of)
    return given


def _to_one_share(group: Ints, has: Floats, level: Floats, free: Floats) -> Floats:
    """What fills the rows of each group to one share of their levels, at most the whole of it, with the `free` of the
    group. Those above that share get nothing."""
    share = has / level
    order = np.lexsort((share, group))
    group, has_, level_, share_ = group[order], has[order], level[order], share[order]
    start = np.concatenate(([True], group[1:] != group[:-1]))
    first = np.maximum.accumulate(np.where(start, np.arange(len(group)), 0))

    def of_group(values: Floats) -> Floats:
        total = np.cumsum(values)
        return total - (total - values)[first]

    # With the emptiest up to this one, the share that they reach. It is right when the next one is above it.
    reached = (free[order] + of_group(has_)) / of_group(level_)
    following = np.append(np.where(start[1:], np.inf, share_[1:]), np.inf)
    right = reached <= following + _EXACT
    number = np.cumsum(start) - 1
    at = np.full(number[-1] + 1, len(group), dtype=np.int64)
    np.minimum.at(at, number[right], np.flatnonzero(right))
    filled = np.minimum(reached[at[number]], 1.0)
    parts = np.empty(len(group))
    parts[order] = np.maximum(filled * level_ - has_, 0.0)
    return parts


def _hand_out(rows: Ints, parent: Ints, given: Floats, left: Floats, level: Floats, of: Asking) -> None:
    """Give what rounding left of each source, one lot at a time to the one with the lowest share, while a lot fits."""
    # Counted in lots: a sum of rounded quantities would be off by more with each one, and ask for a lot too many.
    lot = of.lot[rows]
    has, wants, least = (np.rint(amount[rows] / lot).astype(np.int64) for amount in (given, of.wanted, of.first))
    step = np.where(has > 0, 1, least) * lot
    more = (has < wants) & (step <= left[parent[rows]] + _EXACT)
    order = np.flatnonzero(more)
    order = order[np.argsort(parent[rows[order]], kind="stable")]
    ends = np.flatnonzero(np.diff(parent[rows[order]])) + 1
    for members in np.split(order, ends):
        if not len(members):
            continue
        there = float(left[parent[rows[members[0]]]])
        waiting = [((of.position[rows[one]] + given[rows[one]]) / level[one], one) for one in members.tolist()]
        heapq.heapify(waiting)
        steps = _STEPS * len(members)
        while waiting:
            _, one = heapq.heappop(waiting)
            size, lots = float(lot[one]), 1 if has[one] else int(least[one])
            if lots * size > there + _EXACT:
                continue  # and never will: what is left only gets less
            steps -= 1
            if steps < 0:
                lots = max(lots, min(int(there / size + _EXACT), int(wants[one] - has[one])))
            has[one] += lots
            there -= lots * size
            row = rows[one]
            given[row] = min(round(int(has[one]) * size, DECIMALS), float(of.wanted[row]))
            if has[one] < wants[one]:
                heapq.heappush(waiting, ((of.position[row] + given[row]) / level[one], one))


# ---- limits ------------------------------------------------------------------------------------------------ #

BY_CENTRE, BY_ROUTE = 1, 2  # what cut a transfer
_AT_ONCE = 100_000  # transfers held as Python numbers


def within_limits(
    quantity: Floats,
    lot: Floats,
    first: Floats,
    centre: Ints,
    route: Ints,
    room: dict[int, float],
    takes: tuple[Floats, Floats] | None = None,
) -> tuple[Floats, npt.NDArray[np.int8]]:
    """What each transfer gets, the most urgent first, and which limit cut it (0: none). `centre` and `route` name the
    limits of each, -1 without one, and `room` says what is left of each. `takes`: what one of each transfer's item is
    in the unit of its centre's limit, and in that of its route's; without it, 1."""
    each = np.ones(len(quantity))
    by_centre, by_way = takes or (each, each)
    gets, cut = quantity.copy(), np.zeros(len(quantity), dtype=np.int8)
    left = {number: max(0.0, amount) for number, amount in room.items()}
    for start in range(0, len(quantity), _AT_ONCE):
        some = slice(start, start + _AT_ONCE)
        rows = zip(
            *(values[some].tolist() for values in (quantity, lot, first, centre, route, by_centre, by_way)), strict=True
        )
        for place, (wanted, size, least, from_centre, by_route, in_centre, on_way) in enumerate(rows, start):
            at_centre = left[from_centre] / in_centre if from_centre >= 0 else np.inf  # in the item's own unit
            on_route = left[by_route] / on_way if by_route >= 0 else np.inf
            most = min(at_centre, on_route)
            given = wanted
            if wanted > most + _EXACT:
                given = min(wanted, round(int(most / size + _EXACT) * size, DECIMALS))
                if given + _EXACT < least:
                    given = 0.0
                gets[place], cut[place] = given, BY_ROUTE if on_route < at_centre else BY_CENTRE
            if from_centre >= 0:
                left[from_centre] = max(0.0, left[from_centre] - given * in_centre)
            if by_route >= 0:
                left[by_route] = max(0.0, left[by_route] - given * on_way)
    return gets, cut
