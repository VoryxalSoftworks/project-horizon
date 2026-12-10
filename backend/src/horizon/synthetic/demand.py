"""Demand for one block of series: true demand, what the ERP recorded, and the state of each period.

Each block of RNG_BLOCK series draws from its own stream, `SeedSequence(seed, spawn_key=(1, block))`,
and every draw has a fixed shape. A block's output therefore depends only on the seed and the profile,
never on how blocks are grouped into chunks or on which machine runs them.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
import numpy.typing as npt

from horizon.synthetic.hierarchies import MasterData
from horizon.synthetic.periods import MONTHS_PER_YEAR, WEEKS_PER_YEAR, Calendar
from horizon.synthetic.profiles import RNG_BLOCK, Profile

# Syntetos–Boylan classes (04-forecasting-engine §3) and the share of series drawn in each.
CLASSES = ("smooth", "erratic", "intermittent", "lumpy")
_CLASS_SHARE = (0.45, 0.20, 0.20, 0.15)
SMOOTH, ERRATIC, INTERMITTENT, LUMPY = range(4)

# Truth states of a series-period. The canonical file folds observed and recorded_zero into
# `observed` (01-domain-model §4.1); the truth file keeps them apart.
STATES = ("inactive", "observed", "recorded_zero", "missing", "censored")
INACTIVE, OBSERVED, RECORDED_ZERO, MISSING, CENSORED = range(5)

_PROMOTED_SERIES = 0.5
_STOCKOUT_SERIES = 0.3
_GAP_RATE = 0.01  # periods missing from the extract


@dataclass(frozen=True, slots=True)
class Block:
    first_series: int
    demand_class: npt.NDArray[np.int64]  # (series,)
    true_demand: npt.NDArray[np.int64]  # (series, periods); 0 outside the active range
    recorded: npt.NDArray[np.int64]  # what the ERP holds; lower than true demand in stockouts
    state: npt.NDArray[np.int64]  # one of STATES, by index
    promotion: npt.NDArray[np.bool_]

    @property
    def size(self) -> int:
        return int(self.demand_class.shape[0])


def block_count(series: int) -> int:
    return math.ceil(series / RNG_BLOCK)


def demand_rng(seed: int, block: int) -> np.random.Generator:
    return np.random.default_rng(np.random.SeedSequence(seed, spawn_key=(1, block)))


def generate_block(block: int, profile: Profile, master: MasterData, calendar: Calendar) -> Block:
    first = block * RNG_BLOCK
    n = min(RNG_BLOCK, profile.series - first)
    periods = len(calendar.starts)
    per_year = WEEKS_PER_YEAR if profile.bucket == "week" else MONTHS_PER_YEAR
    per_week = WEEKS_PER_YEAR / per_year  # weeks in one period
    rng = demand_rng(profile.seed, block)
    shape = (n, periods)

    # Per-series parameters. The order of draws is part of the output contract: append, never reorder.
    demand_class = rng.choice(len(CLASSES), size=n, p=_CLASS_SHARE).astype(np.int64)
    level = rng.lognormal(2.3, 0.9, n) * per_week
    level = np.where(demand_class == SMOOTH, np.maximum(level, 8.0 * per_week), level)
    trend_per_year = rng.normal(0.0, 0.08, n)
    amplitude = rng.uniform(0.05, 0.35, n)
    phase = rng.uniform(0.0, 2 * math.pi, n)
    holiday_effect = rng.uniform(-0.6, 0.0, n)  # share of a holiday's demand that is lost
    black_friday_uplift = rng.uniform(0.0, 0.8, n)
    year_end_uplift = rng.uniform(0.0, 0.5, n)
    promotion_rate = np.where(rng.random(n) < _PROMOTED_SERIES, rng.uniform(0.02, 0.06, n), 0.0)
    promotion_uplift = rng.uniform(0.3, 1.2, n)
    occurrence_sparse = rng.uniform(0.15, 0.6, n)
    dispersion_low = rng.uniform(10.0, 40.0, n)  # gamma shape: high shape, low variance
    dispersion_high = rng.uniform(0.4, 1.2, n)
    stockout_rate = np.where(rng.random(n) < _STOCKOUT_SERIES, rng.uniform(0.01, 0.04, n), 0.0)

    sparse = (demand_class == INTERMITTENT) | (demand_class == LUMPY)
    occurrence = np.where(sparse, occurrence_sparse, 1.0)
    gamma_shape = np.where((demand_class == SMOOTH) | (demand_class == INTERMITTENT), dispersion_low, dispersion_high)

    # Expected demand per period.
    t = np.arange(periods, dtype=np.float64)
    trend = np.clip(np.exp(trend_per_year[:, None] * (t - periods) / per_year), 0.3, 3.0)
    season = 1.0 + amplitude[:, None] * np.sin(2 * math.pi * calendar.year_fraction + phase[:, None])
    lost = calendar.holiday_days / np.maximum(calendar.working_days, 1)
    holiday = 1.0 + holiday_effect[:, None] * lost
    peaks = 1.0 + black_friday_uplift[:, None] * calendar.black_friday + year_end_uplift[:, None] * calendar.year_end

    promotion_start = rng.random(shape) < promotion_rate[:, None]
    promotion_second = rng.random(shape) < 0.4
    promotion = promotion_start.copy()
    promotion[:, 1:] |= promotion_start[:, :-1] & promotion_second[:, 1:]
    uplift = 1.0 + promotion_uplift[:, None] * promotion

    mean = level[:, None] * trend * season * holiday * peaks * uplift

    # Size when demand occurs (gamma-Poisson), then whether it occurs.
    size_mean = mean / occurrence[:, None]
    rate = rng.gamma(np.broadcast_to(gamma_shape[:, None], shape), size_mean / gamma_shape[:, None])
    size = rng.poisson(rate).astype(np.int64)
    size = np.where(sparse[:, None], np.maximum(size, 1), size)
    occurs = rng.random(shape) < occurrence[:, None]
    true_demand = np.where(occurs, size, 0)

    # Stockouts of 1 to 3 periods censor what the ERP records.
    stockout_start = rng.random(shape) < stockout_rate[:, None]
    second = rng.random(shape) < 0.5
    third = rng.random(shape) < 0.5
    stockout = stockout_start.copy()
    carried = np.zeros(shape, dtype=np.bool_)
    carried[:, 1:] = stockout_start[:, :-1] & second[:, 1:]
    stockout |= carried
    stockout[:, 1:] |= carried[:, :-1] & third[:, 1:]
    sold_share = rng.uniform(0.0, 0.6, shape)
    gap = rng.random(shape) < _GAP_RATE

    items = master.series_item[first : first + n]
    period = np.arange(periods)[None, :]
    active = (period >= master.items.launch_index[items][:, None]) & (period < master.items.end_index[items][:, None])

    recorded = np.where(stockout, np.floor(true_demand * sold_share).astype(np.int64), true_demand)
    state = np.select(
        [~active, gap, stockout, recorded == 0],
        [INACTIVE, MISSING, CENSORED, RECORDED_ZERO],
        default=OBSERVED,
    ).astype(np.int64)
    return Block(
        first_series=first,
        demand_class=demand_class,
        true_demand=np.where(active, true_demand, 0),
        recorded=np.where((state == INACTIVE) | (state == MISSING), 0, recorded),
        state=state,
        promotion=promotion & active,
    )
