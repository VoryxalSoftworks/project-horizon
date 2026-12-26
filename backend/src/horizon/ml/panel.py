"""A demand panel: series × periods, with a quantity and a state in every cell (01-domain-model §4.1).

The engine works on matrices, while the lake holds one row per series and period, a file per month. `PanelBuilder`
takes the files one at a time, so memory is the panel itself, not the rows.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import date

import numpy as np
import numpy.typing as npt
import pyarrow as pa
import pyarrow.compute as pc

from horizon.core.canonical.contracts import BUCKETS, Bucket, Grain
from horizon.ml.metrics import Matrix

MISSING, OBSERVED, CENSORED = 0, 1, 2
SEASON_LENGTH: dict[Bucket, int] = {"day": 7, "week": 52, "month": 12}  # periods
Periods = npt.NDArray[np.datetime64]
States = npt.NDArray[np.int8]
_STATE_NAMES = pa.array(["missing", "observed", "censored"])  # by code
_INDEX = "__series"
BLOCK_CELLS = 260_000  # computed at a time, which bounds memory whatever the bucket and the window


@dataclass(frozen=True, slots=True)
class AheadFeatures:
    """Features known ahead of time (the calendar's), per series and period, on their own axis of periods: from the
    panel's first period to the last of the forecast's horizon. Series that share a location share a group."""

    names: tuple[str, ...]
    group: npt.NDArray[np.int64]  # (series,): a row of `values`
    values: npt.NDArray[np.float32]  # (groups, periods, features); NaN where unknown

    def rows(self, rows: npt.NDArray[np.int64] | slice) -> AheadFeatures:
        return AheadFeatures(self.names, self.group[rows], self.values)

    def at(self, series: npt.NDArray[np.int64], periods: npt.NDArray[np.int64]) -> npt.NDArray[np.float32]:
        """(cells, features) for each series and period; NaN outside the axis."""
        inside = (periods >= 0) & (periods < self.values.shape[1])
        found = np.full((len(series), len(self.names)), np.nan, dtype=np.float32)
        found[inside] = self.values[self.group[series[inside]], periods[inside]]
        return found


@dataclass(frozen=True, slots=True)
class Panel:
    """What was known at the as-of date. `quantity` is NaN where the state is missing."""

    series: pa.Table  # one row per series, its grain keys, in key order
    bucket: Bucket
    periods: Periods  # first day of each period, oldest first
    quantity: Matrix  # (series, periods)
    state: States  # (series, periods)
    # (series, periods): a known event explains the period's demand (holiday, commercial date, campaign); None when
    # no calendar was given. Cleansing keeps a peak there (`horizon.ml.cleansing`).
    explained: npt.NDArray[np.bool_] | None = None
    ahead: AheadFeatures | None = None  # the calendar's, from the first period on; None without one
    # (series, periods): what the inventory balances say, in the codes of `horizon.ml.stockouts`; None without them.
    # Only the backtest reads it: each origin finds its stockouts with the periods before it.
    stock: npt.NDArray[np.int8] | None = None
    # (series, periods): before the item's launch or after the end of its sales, so a period without stock there is no
    # stockout. None when nothing says so. It goes with `stock`.
    not_sold: npt.NDArray[np.bool_] | None = None

    def with_explained(self, explained: npt.NDArray[np.bool_] | None) -> Panel:
        if explained is not None and explained.shape != self.quantity.shape:
            raise ValueError("the explained periods must have the panel's shape")
        return replace(self, explained=explained)

    def with_ahead(self, ahead: AheadFeatures | None) -> Panel:
        if ahead is not None and len(ahead.group) != self.series.num_rows:
            raise ValueError("the features known ahead must have one group per series")
        return replace(self, ahead=ahead)

    def with_stock(self, stock: npt.NDArray[np.int8] | None) -> Panel:
        if stock is not None and stock.shape != self.quantity.shape:
            raise ValueError("the stock must have the panel's shape")
        return replace(self, stock=stock)

    def with_not_sold(self, not_sold: npt.NDArray[np.bool_] | None) -> Panel:
        if not_sold is not None and not_sold.shape != self.quantity.shape:
            raise ValueError("the periods the item was not sold in must have the panel's shape")
        return replace(self, not_sold=not_sold)

    def rows(self, rows: slice) -> Panel:
        """The series of `rows`, with everything that goes with them."""
        series = self.series.slice(rows.start, rows.stop - rows.start)
        explained = None if self.explained is None else self.explained[rows]
        ahead = None if self.ahead is None else self.ahead.rows(rows)
        stock = None if self.stock is None else self.stock[rows]
        not_sold = None if self.not_sold is None else self.not_sold[rows]
        quantity, state = self.quantity[rows], self.state[rows]
        return Panel(series, self.bucket, self.periods, quantity, state, explained, ahead, stock, not_sold)

    def until(self, cut: int) -> Panel:
        """The first `cut` periods. The features known ahead stay whole: they are known beyond the cut."""
        explained = None if self.explained is None else self.explained[:, :cut]
        return Panel(
            self.series,
            self.bucket,
            self.periods[:cut],
            self.quantity[:, :cut],
            self.state[:, :cut],
            explained,
            self.ahead,
            None if self.stock is None else self.stock[:, :cut],
            None if self.not_sold is None else self.not_sold[:, :cut],
        )


def blocks(panel: Panel) -> Iterator[slice]:
    """The series of `panel` in slices of about `BLOCK_CELLS` cells; an empty panel has one, empty."""
    count, periods = panel.quantity.shape
    size = max(BLOCK_CELLS // periods, 1)
    return (slice(start, min(start + size, count)) for start in range(0, max(count, 1), size))


def complete_periods(bucket: Bucket, as_of: date, window: int) -> Periods:
    """The last `window` periods that had ended at the start of `as_of`. The period `as_of` is in is left out:
    a part of a week would look like a drop in demand."""
    if window < 1:
        raise ValueError(f"the history window must be positive, got {window}")
    day = np.datetime64(as_of, "D")
    back = np.arange(-window, 0)
    if bucket == "day":
        return np.asarray(day + back.astype("timedelta64[D]"))
    if bucket == "week":  # weeks start on Monday, and weekday() is 0 on one
        return np.asarray(day + (7 * back - as_of.weekday()).astype("timedelta64[D]"))
    if bucket == "month":
        return np.asarray(day.astype("datetime64[M]") + back.astype("timedelta64[M]"), dtype="datetime64[D]")
    raise ValueError(f"bucket is one of {BUCKETS}, got {bucket!r}")


def periods_after(bucket: Bucket, last: np.datetime64, count: int) -> Periods:
    """The first day of each of the `count` periods after the period that starts on `last`."""
    if count < 1:
        raise ValueError(f"the number of periods must be positive, got {count}")
    ahead = np.arange(1, count + 1)
    day = np.datetime64(last, "D")
    if bucket == "day":
        return np.asarray(day + ahead.astype("timedelta64[D]"))
    if bucket == "week":
        return np.asarray(day + (7 * ahead).astype("timedelta64[D]"))
    if bucket == "month":
        return np.asarray(day.astype("datetime64[M]") + ahead.astype("timedelta64[M]"), dtype="datetime64[D]")
    raise ValueError(f"bucket is one of {BUCKETS}, got {bucket!r}")


class PanelBuilder:
    """Collects canonical `demand_history` tables into a panel. Rows outside the window, so any row after the
    as-of date, are ignored: nothing computed from the panel can have seen them."""

    def __init__(self, grain: Grain, *, as_of: date, window: int) -> None:
        self._grain = grain
        self._periods = complete_periods(grain.bucket, as_of, window)
        self._keys = sorted(grain.keys)
        columns: dict[str, pa.DataType] = {**dict.fromkeys(self._keys, pa.string()), _INDEX: pa.int64()}
        self._series = pa.schema(columns).empty_table()
        self._quantity: Matrix = np.empty((0, window))
        self._state: States = np.empty((0, window), dtype=np.int8)

    @property
    def first_period(self) -> date:
        return date.fromisoformat(str(self._periods[0]))

    @property
    def last_period(self) -> date:
        return date.fromisoformat(str(self._periods[-1]))

    def add(self, table: pa.Table) -> None:
        rows = table.select([*self._keys, "period_start", "quantity", "observation_state"])
        period_start = rows.column("period_start")
        rows = rows.filter(
            pc.and_(
                pc.greater_equal(period_start, pa.scalar(self.first_period, pa.date32())),
                pc.less_equal(period_start, pa.scalar(self.last_period, pa.date32())),
            )
        )
        if rows.num_rows == 0:
            return
        if any(rows.column(key).null_count for key in self._keys):  # a join would drop the row
            raise ValueError("a row has no value for a key of the grain")
        self._add_series(rows.select(self._keys))
        rows = rows.join(self._series, keys=self._keys, join_type="inner")
        days = rows.column("period_start").to_numpy().astype("datetime64[D]")
        period = np.searchsorted(self._periods, days)
        if not np.array_equal(self._periods[period], days):
            raise ValueError("a row's period does not start where the grain's periods do")
        cell = _ints(rows.column(_INDEX)) * len(self._periods) + period
        state = self._state.reshape(-1)  # a view, as is the one of the quantities
        if len(np.unique(cell)) != len(cell) or state[cell].any():
            raise ValueError("a series has two rows for one period")
        codes = np.asarray(pc.index_in(rows.column("observation_state"), value_set=_STATE_NAMES), dtype=np.int64)
        state[cell] = codes
        quantity = rows.column("quantity").to_numpy()  # a null is NaN
        self._quantity.reshape(-1)[cell] = np.where(codes == MISSING, np.nan, quantity)

    def build(self) -> Panel:
        """The panel. The builder is empty afterwards, so that memory does not hold the matrices twice."""
        ordered = self._series.sort_by([(key, "ascending") for key in self._keys])
        index = _ints(ordered.column(_INDEX))
        series = ordered.select(self._keys).combine_chunks()
        quantity = self._quantity[index]
        self._quantity = self._quantity[:0].copy()
        state = self._state[index]
        self._state = self._state[:0].copy()
        self._series = self._series.slice(0, 0)
        return Panel(series, self._grain.bucket, self._periods, quantity, state)

    def _add_series(self, keys: pa.Table) -> None:
        known = self._series.num_rows
        found = keys.group_by(self._keys).aggregate([])
        new = found.join(self._series, keys=self._keys, join_type="left anti").select(self._keys)
        if new.num_rows == 0:
            return
        numbered = new.append_column(_INDEX, pa.array(np.arange(known, known + new.num_rows)))
        self._series = pa.concat_tables([self._series, numbered]).combine_chunks()
        if self._series.num_rows > len(self._state):  # by half, so that new series in every file cost few copies
            size = max(self._series.num_rows, len(self._state) * 3 // 2)
            quantity, state = self._quantity, self._state
            self._quantity = np.full((size, quantity.shape[1]), np.nan)
            self._quantity[: len(quantity)] = quantity
            self._state = np.full((size, state.shape[1]), MISSING, dtype=np.int8)
            self._state[: len(state)] = state


def _ints(column: pa.ChunkedArray[pa.Scalar[pa.DataType]]) -> npt.NDArray[np.int64]:
    return column.to_numpy().astype(np.int64)
