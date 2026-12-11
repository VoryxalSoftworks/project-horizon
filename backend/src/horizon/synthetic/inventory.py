"""Stockouts and inventory snapshots at item × location × period (01-domain-model §2.2).

A stockout belongs to an item at a location: every customer and channel of that pair loses sales in the
same periods. The schedule comes from counter-based draws keyed by (item, location, period), so every
series of a pair, in whatever block it is generated, and the inventory file agree on it.

Snapshots are opening balances at the period start. On hand is zero in every stockout period and positive
in every other active period; it follows the stockout schedule, not a flow simulation of the pair's sales.
The replenishment that ends a stockout is in transit in the following period. Quantities use only
arithmetic that IEEE 754 rounds identically everywhere, so the files are byte-identical on any machine.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import numpy.typing as npt

from horizon.synthetic.counter_rng import uniform
from horizon.synthetic.hierarchies import MasterData
from horizon.synthetic.periods import MONTHS_PER_YEAR, WEEKS_PER_YEAR, Calendar
from horizon.synthetic.profiles import RNG_BLOCK, Profile

_STOCKOUT_PRONE = 0.3  # share of item-locations that ever run out
_MAX_LENGTH = 3  # periods

# Streams of the counter-based draws. Each one is part of the output contract: never reuse or renumber.
_PRONE, _RATE, _START, _LONGER, _LONGEST = 1, 2, 3, 4, 5
_SCALE, _COVER, _TRANSIT, _TRANSIT_SIZE, _ALLOCATED, _BLOCKED, _BLOCKED_SIZE = 6, 7, 8, 9, 10, 11, 12

IntArray = npt.NDArray[np.int64]
BoolArray = npt.NDArray[np.bool_]


def stockout_schedule(seed: int, item: IntArray, location: IntArray, *, periods: int) -> BoolArray:
    """(pairs, periods): True where the item is out of stock at the location.

    About 30 % of pairs are prone; a prone pair starts a stockout in 1–4 % of periods and it lasts 1 period
    (50 %), 2 (25 %) or 3 (25 %).
    """
    i, loc = item[:, None], location[:, None]
    t = np.arange(periods)[None, :]
    prone = uniform(seed, _PRONE, i, loc) < _STOCKOUT_PRONE
    rate = np.where(prone, 0.01 + 0.03 * uniform(seed, _RATE, i, loc), 0.0)
    start = uniform(seed, _START, i, loc, t) < rate
    length = 1 + (uniform(seed, _LONGER, i, loc, t) < 0.5) * (1 + (uniform(seed, _LONGEST, i, loc, t) < 0.5))
    out = start.copy()
    for lag in range(1, _MAX_LENGTH):
        out[:, lag:] |= start[:, :-lag] & (length[:, :-lag] > lag)
    return out


def in_transit_after_stockout(schedule: BoolArray) -> BoolArray:
    """True in the period right after a stockout ends: the replenishment is on its way."""
    arriving = np.zeros_like(schedule)
    arriving[:, 1:] = schedule[:, :-1] & ~schedule[:, 1:]
    return arriving


@dataclass(frozen=True, slots=True)
class Inventory:
    """Snapshots of the pairs whose first series is in one block, in series order."""

    item: IntArray  # (pairs,)
    location: IntArray  # (pairs,)
    active: BoolArray  # (pairs, periods): the item is sold in the period
    on_hand: IntArray  # (pairs, periods)
    in_transit: IntArray
    allocated: IntArray
    blocked: IntArray


def inventory_block(block: int, profile: Profile, master: MasterData, calendar: Calendar) -> Inventory:
    first = block * RNG_BLOCK
    rows = np.arange(first, min(first + RNG_BLOCK, profile.series))
    owners = rows[master.pair_owner[rows]]
    item, location = master.series_item[owners], master.series_location[owners]
    periods = len(calendar.starts)
    per_week = WEEKS_PER_YEAR / (WEEKS_PER_YEAR if profile.bucket == "week" else MONTHS_PER_YEAR)
    seed = profile.seed
    i, loc = item[:, None], location[:, None]
    t = np.arange(periods)[None, :]

    out = stockout_schedule(seed, item, location, periods=periods)
    # Units sold per period by the pair: 1 to 400 a week, skewed to small (u³), scaled to the bucket. Only
    # +, - and × on counter-based draws: IEEE 754 rounds them the same on every CPU, unlike exp or log.
    u = uniform(seed, _SCALE, i, loc)
    scale = (1.0 + 399.0 * u * u * u) * per_week
    cover = 1.0 + 7.0 * uniform(seed, _COVER, i, loc, t)  # periods of demand in stock
    stocked = np.maximum(1, np.rint(scale * cover)).astype(np.int64)
    on_hand = np.where(out, 0, stocked)

    restock = in_transit_after_stockout(out) | (uniform(seed, _TRANSIT, i, loc, t) < 0.15)
    in_transit = np.where(restock, np.rint(scale * (1.0 + 4.0 * uniform(seed, _TRANSIT_SIZE, i, loc, t))), 0)
    allocated = np.floor(on_hand * 0.3 * uniform(seed, _ALLOCATED, i, loc, t)).astype(np.int64)
    blocked_share = np.where(
        uniform(seed, _BLOCKED, i, loc, t) < 0.05, 0.1 * uniform(seed, _BLOCKED_SIZE, i, loc, t), 0
    )
    blocked = np.floor((on_hand - allocated) * blocked_share).astype(np.int64)

    active = (t >= master.items.launch_index[item][:, None]) & (t < master.items.end_index[item][:, None])
    return Inventory(
        item=item,
        location=location,
        active=active,
        on_hand=on_hand,
        in_transit=in_transit.astype(np.int64),
        allocated=allocated,
        blocked=blocked,
    )
