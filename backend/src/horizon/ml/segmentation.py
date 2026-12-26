"""ABC and XYZ segments of item-locations (04-forecasting-engine §3, 06-inventory-optimization §5).

- **ABC** is by value share: largest first, A until the first cut of the total, B until the second, C after it. The
  one that crosses a cut is in the class before it, as in class A of the accuracy scores (`backtest.value_class_a`).
- **XYZ** is by forecastability: the coefficient of variation of the de-seasonalised demand, low for X.

The season is removed from two seasons of history on: the mean of each position in the season is taken out, and the
deviation counts the degrees of freedom that takes, or two seasons of noise would look half as variable as they are.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import numpy.typing as npt
import pyarrow as pa
import pyarrow.compute as pc

from horizon.core.canonical.contracts import DEMAND_TYPES
from horizon.ml.classification import MIN_PERIODS, NO_DEMAND, SHORT_HISTORY, UNCLASSIFIED
from horizon.ml.metrics import Matrix
from horizon.ml.panel import CENSORED, MISSING, OBSERVED, SEASON_LENGTH, Panel, States, blocks

METHOD = "abc-xyz-1"  # changes with any change to the segments this module gives
SEGMENT_KEYS = ("item_code", "location_code")  # what a segment is of; a grain without locations has the item's
_TYPE = "demand_type"

Vector = npt.NDArray[np.float64]
Names = npt.NDArray[np.object_]


@dataclass(frozen=True, slots=True)
class Limits:
    a_share: float  # of the total value: A up to here
    b_share: float  # B up to here, C after it
    x_limit: float  # coefficient of variation: X up to here
    y_limit: float  # Y up to here, Z above it


@dataclass(frozen=True, slots=True)
class Segments:
    """One value per series."""

    abc: Names
    xyz: Names
    variation: Vector  # NaN where it cannot be measured, which is Z
    reason: Names  # why it cannot, else None


def segment(panel: Panel, value: Vector, limits: Limits) -> Segments:
    """The segment of every series of `panel`, worth `value`."""
    measured, reason = variation(panel)
    steady = measured <= limits.x_limit
    xyz = np.where(steady, "X", np.where(measured <= limits.y_limit, "Y", "Z")).astype(object)  # NaN is Z
    return Segments(value_classes(value, limits), xyz, measured, reason)


def value_classes(value: Vector, limits: Limits) -> Names:
    """A, B or C for each. Nothing, less than nothing and an unknown value (NaN) are C."""
    worth = np.maximum(np.nan_to_num(value), 0.0)
    order = np.argsort(-worth, kind="stable")
    before = np.empty(len(worth))
    before[order] = np.cumsum(worth[order]) - worth[order]
    total = worth.sum()
    within = np.where(before < limits.a_share * total, "A", np.where(before < limits.b_share * total, "B", "C"))
    return np.where(worth > 0, within, "C").astype(object)


def variation(panel: Panel) -> tuple[Vector, Names]:
    """The coefficient of variation of each series' de-seasonalised demand, and why it has none. Only observed
    periods count, and one whose returns exceed its sales has no demand, as in `classification`."""
    parts = [
        _variation(panel.quantity[block], panel.state[block], SEASON_LENGTH[panel.bucket]) for block in blocks(panel)
    ]
    return np.concatenate([part[0] for part in parts]), np.concatenate([part[1] for part in parts])


def _variation(quantity: Matrix, state: States, season: int) -> tuple[Vector, Names]:
    count, periods = quantity.shape
    known = (state == OBSERVED) & np.isfinite(quantity)
    demand = np.where(known, np.maximum(np.nan_to_num(quantity), 0.0), 0.0)
    observed, peak = known.sum(axis=1), demand.max(axis=1, initial=0.0)
    demand = demand / np.where(peak > 0, peak, 1.0)[:, None]  # so that the squares of large quantities are finite
    mean = demand.sum(axis=1) / np.maximum(observed, 1)

    plain = np.where(known, (demand - mean[:, None]) ** 2, 0.0).sum(axis=1)
    freedom = observed - 1

    seasons = -(-periods // season)
    shape = (count, seasons, season)
    filled, there = np.zeros((count, seasons * season)), np.zeros((count, seasons * season), dtype=bool)
    filled[:, :periods], there[:, :periods] = demand, known
    folded, present = filled.reshape(shape), there.reshape(shape)
    times = present.sum(axis=1)
    level = folded.sum(axis=1) / np.maximum(times, 1)
    rest = np.where(present, (folded - level[:, None, :]) ** 2, 0.0).sum(axis=(1, 2))
    left = observed - (times > 0).sum(axis=1)
    span = np.where(observed > 0, periods - np.argmax(known, axis=1) - np.argmax(known[:, ::-1], axis=1), 0)
    seasonal = (span >= 2 * season) & (left >= MIN_PERIODS)  # fewer say too little about the spread

    squares, freedom = np.where(seasonal, rest, plain), np.where(seasonal, left, freedom)
    short, none = observed < MIN_PERIODS, peak <= 0
    measured = np.sqrt(squares / np.maximum(freedom, 1)) / np.where(mean > 0, mean, 1.0)
    reason = np.full(count, None, dtype=object)
    reason[none], reason[short] = UNCLASSIFIED[NO_DEMAND], UNCLASSIFIED[SHORT_HISTORY]
    return np.where(short | none, np.nan, measured), reason


def by_item_location(panel: Panel, *totals: Vector) -> tuple[Panel, tuple[Vector, ...]]:
    """`panel` and the `totals` of its series added up to the item-location, in key order.

    A period is censored if a stockout limited any of its series, else observed if any is. Demand types record the
    same demand (an order, then its invoice), so an item-location uses only the first of `DEMAND_TYPES` it has, which
    stays among the keys. A total nothing says is NaN."""
    keys = [key for key in SEGMENT_KEYS if key in panel.series.column_names]
    rows = panel.series.select(keys)
    kept = np.arange(panel.series.num_rows)
    if _TYPE in panel.series.column_names:
        rank = np.asarray(pc.index_in(panel.series.column(_TYPE), value_set=pa.array(DEMAND_TYPES)), dtype=np.int64)
        index, groups = _numbered(rows)
        first = np.full(groups.num_rows, len(DEMAND_TYPES))
        np.minimum.at(first, index, rank)
        kept = np.flatnonzero(rank == first[index])
        rows, keys = panel.series.select([*keys, _TYPE]).take(kept), [*keys, _TYPE]
    index, groups = _numbered(rows)

    count, periods = groups.num_rows, len(panel.periods)
    quantity, state = panel.quantity[kept], panel.state[kept]
    demand = np.zeros((count, periods))
    np.add.at(demand, index, np.nan_to_num(quantity))
    numbers, observed, censored = (np.zeros((count, periods), dtype=bool) for _ in range(3))
    np.logical_or.at(numbers, index, np.isfinite(quantity))
    np.logical_or.at(observed, index, state == OBSERVED)
    np.logical_or.at(censored, index, state == CENSORED)
    states = np.where(censored, CENSORED, np.where(observed, OBSERVED, MISSING)).astype(np.int8)
    summed = Panel(groups, panel.bucket, panel.periods, np.where(numbers, demand, np.nan), states)
    return summed, tuple(_added(total[kept], index, count) for total in totals)


def _added(total: Vector, index: npt.NDArray[np.int64], count: int) -> Vector:
    added, known = np.zeros(count), np.zeros(count, dtype=bool)
    np.add.at(added, index, np.nan_to_num(total))
    np.logical_or.at(known, index, np.isfinite(total))
    return np.where(known, added, np.nan)


def _numbered(rows: pa.Table) -> tuple[npt.NDArray[np.int64], pa.Table]:
    """The distinct rows in key order, and which of them each row is."""
    keys = rows.column_names
    groups = rows.group_by(keys, use_threads=False).aggregate([]).select(keys)
    groups = groups.sort_by([(key, "ascending") for key in keys]).combine_chunks()
    numbered = groups.append_column("__group", pa.array(np.arange(groups.num_rows)))
    placed = rows.append_column("__row", pa.array(np.arange(rows.num_rows)))
    found = placed.join(numbered, keys=keys, join_type="inner").sort_by("__row")
    return found.column("__group").to_numpy().astype(np.int64), groups
