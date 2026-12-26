"""Stockouts found from inventory (04-forecasting-engine §4, issue #230).

A tenant's file marks the periods it knows were limited by a stockout as `censored`. Inventory finds the others:
an observed period in which the item had no stock on hand and sold less than its expected demand (§4.1) is
treated as censored too, for classification and for cleansing. The stored history never changes; the panel that
classification and cleansing see is a copy with those periods marked.

What a period without stock sold says little about its demand, so the expected demand it is compared with comes from
the other periods. With the zeros of a long stockout in it, that demand would fall to zero and hide the stockout (#354).

Balances may be rarer than the periods (#363). Between two consecutive empty ones there was no stock either, when
every period between them recorded a demand of zero: a delivery would still be there at the second balance. A sale
proves that one came, and nobody knows which periods it lasted, so those periods stay as recorded.

An item that is no longer sold has no stock and no demand after its last sale, which looks like a stockout. Demand and
balances cannot tell the two apart, but master data can (`not_sold`, #361): those periods stay as recorded. So do the
ones that ended before an item's launch, when it had no stock yet (#388).

A balance belongs to the period that contains its date, and only balances inside the panel's periods count: a
panel ends at its as-of date, so nothing found here can have seen a later balance. When the grain has a location
a series uses the stock of its item there; without one its item is out of stock only when no location has any.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date

import numpy as np
import numpy.typing as npt
import pyarrow as pa
import pyarrow.compute as pc

from horizon.ml.classification import SHORT_HISTORY, Classification, classify
from horizon.ml.cleansing import CleansingSettings, expected_demand
from horizon.ml.metrics import Matrix
from horizon.ml.panel import CENSORED, OBSERVED, Panel

METHOD = "in-stock-4"  # changes with any change to which periods this module finds
# What the balances of a period say. One empty balance makes a period out of stock (`had_none`), and the codes after
# OUT_OF_STOCK, whose first and last balances are empty, say which of those two had stock: the last, the first or both.
NO_BALANCE, IN_STOCK, OUT_OF_STOCK, RESTOCKED, RAN_OUT, EMPTY_BETWEEN = 0, 1, 2, 3, 4, 5
Stock = npt.NDArray[np.int8]
Mask = npt.NDArray[np.bool_]
_INDEX = "__series"
_NONE_YET = 127  # after any balance of a period: 2 x day + 1 is at most 61
_NEXT = {"day": np.timedelta64(1, "D"), "week": np.timedelta64(7, "D")}


class StockBuilder:
    """Collects canonical `inventory_snapshot` tables, one file at a time, into a matrix shaped like `panel`."""

    def __init__(self, panel: Panel) -> None:
        self._keys = ["item_code", "location_code"] if "location_code" in panel.series.column_names else ["item_code"]
        index = pa.array(np.arange(panel.series.num_rows, dtype=np.int64))
        self._series = panel.series.select(self._keys).append_column(_INDEX, index)
        self._periods = panel.periods
        self._first, self._end = _day(panel.periods[0]), _day(_end(panel))
        # Of each period, its first and last balance as 2 x day of the period + which it was, and if any was empty.
        # On the same day the empty one counts, whatever the order of the files.
        self._opening: Stock = np.full(panel.quantity.shape, _NONE_YET, dtype=np.int8)
        self._closing: Stock = np.full(panel.quantity.shape, -1, dtype=np.int8)
        self._empty: Mask = np.zeros(panel.quantity.shape, dtype=np.bool_)

    @property
    def first_day(self) -> date:
        return self._first

    @property
    def end_day(self) -> date:
        """The day after the last period: balances on it or later are not read."""
        return self._end

    def add(self, table: pa.Table) -> None:
        rows = table.select([*self._keys, "snapshot_date", "on_hand"])
        day = rows.column("snapshot_date")
        rows = rows.filter(
            pc.and_(
                pc.greater_equal(day, pa.scalar(self._first, pa.date32())),
                pc.less(day, pa.scalar(self._end, pa.date32())),
            )
        )
        if rows.num_rows == 0:
            return
        # The most that any location had: a negative balance cannot hide another location's stock.
        totals = rows.group_by([*self._keys, "snapshot_date"]).aggregate([("on_hand", "max")])
        totals = totals.join(self._series, keys=self._keys, join_type="inner")
        if totals.num_rows == 0:
            return
        days = totals.column("snapshot_date").to_numpy().astype("datetime64[D]")
        period = np.searchsorted(self._periods, days, side="right") - 1
        series = totals.column(_INDEX).to_numpy().astype(np.int64)
        empty = totals.column("on_hand_max").to_numpy() <= 0
        day_of_period = (days - self._periods[period]).astype(np.int8)
        np.minimum.at(self._opening, (series, period), 2 * day_of_period + ~empty)
        np.maximum.at(self._closing, (series, period), 2 * day_of_period + empty)
        np.logical_or.at(self._empty, (series, period), empty)

    def build(self) -> Stock:
        opened, closed = self._opening % 2 == 1, self._closing % 2 == 0  # with stock
        ends = np.where(opened, np.where(closed, EMPTY_BETWEEN, RAN_OUT), np.where(closed, RESTOCKED, OUT_OF_STOCK))
        known = np.where(self._empty, ends, IN_STOCK)
        return np.where(self._closing < 0, NO_BALANCE, known).astype(np.int8)


def had_none(stock: Stock) -> Mask:
    """The periods with an empty balance."""
    none: Mask = stock >= OUT_OF_STOCK
    return none


def not_sold(panel: Panel, items: pa.Table, launches: pa.Table | None = None) -> Mask:
    """The periods of `panel`, which has its `stock`, in which an item was not on sale.

    After the end of sales of the `items` that are no longer sold (`item_code`, `last_day_sold`). With a last day they
    start after its period. Without one they start after the last period that had stock, or sold without a balance to
    say so: the final run of periods without stock. What sold in a period of that run does not end it: a last sale of
    what was left looks the same.

    Before the `launches` (`item_code`, `launch_date`): the periods that ended before that date. The one it is in is
    one of sales."""
    mask: Mask = np.zeros(panel.quantity.shape, dtype=np.bool_)
    if panel.stock is None:
        return mask
    if launches is not None:
        rows, first_day = _dates_of(panel, launches, "launch_date")
        next_period = np.append(panel.periods[1:], _end(panel))
        mask[rows] = next_period[None] <= first_day[:, None]

    rows, ends = _dates_of(panel, items, "last_day_sold")
    dated = ~np.isnat(ends)
    mask[rows[dated]] |= panel.periods[None] > ends[dated, None]

    open_ended = rows[~dated]
    stock, quantity = panel.stock[open_ended], panel.quantity[open_ended]
    sold_unseen = (stock == NO_BALANCE) & np.isfinite(quantity) & (quantity > 0)  # a return is no sale
    alive = ~np.isin(stock, (NO_BALANCE, OUT_OF_STOCK)) | sold_unseen
    mask[open_ended] |= ~np.logical_or.accumulate(alive[:, ::-1], axis=1)[:, ::-1]
    return mask


def _dates_of(panel: Panel, items: pa.Table, column: str) -> tuple[npt.NDArray[np.int64], npt.NDArray[np.datetime64]]:
    """The series of `panel` whose item is one of `items`, and the date that `column` has for each."""
    codes = items.column("item_code")
    found = pc.index_in(panel.series.column("item_code"), value_set=codes.combine_chunks())
    rows = np.flatnonzero(pc.is_valid(found).to_numpy())
    dates = items.column(column).take(found.drop_null())
    return rows, dates.to_numpy(zero_copy_only=False).astype("datetime64[D]")


def find_stockouts(
    panel: Panel, stock: Stock, settings: CleansingSettings | None = None, off_sale: Mask | None = None
) -> Mask:
    """The observed periods with no stock on hand, by a balance or between two empty ones, that sold less than their
    expected demand, which is estimated from the periods that are not among them. A series with too few of those to be
    classified has none. With stockout corrections turned off there are none: a period would be censored and never
    filled. Nor is there one where the item was `off_sale` (`not_sold`)."""
    if not (settings or CleansingSettings()).stockouts:
        return np.zeros(panel.state.shape, dtype=np.bool_)
    empty = had_none(stock) | _unsold_gaps(panel.quantity, stock)
    candidates: Mask = (panel.state == OBSERVED) & np.isfinite(panel.quantity) & empty
    if not candidates.any():
        return candidates
    others = with_stockouts(panel, candidates)
    classes = classify(others)
    expected = expected_demand(others, classes, settings)
    with np.errstate(invalid="ignore"):
        found: Mask = candidates & (panel.quantity < expected) & (classes.code != SHORT_HISTORY)[:, None]
    return found if off_sale is None else found & ~off_sale


def _unsold_gaps(quantity: Matrix, stock: Stock) -> Mask:
    """The periods without a balance between two consecutive empty ones, where every period between the two has a
    recorded demand of zero. A sale, a return or a missing period leaves the whole gap out. In a period with several
    balances, the one nearest to the gap counts."""
    gaps: Mask = np.zeros(stock.shape, dtype=np.bool_)
    rows = np.flatnonzero(had_none(stock).sum(axis=1) > 1)
    if rows.size == 0:
        return gaps
    codes = stock[rows]
    unknown = codes == NO_BALANCE
    periods = np.arange(stock.shape[1], dtype=np.int32)
    last = periods.size - 1
    # The nearest balance on each side. Without one it is the first or last period, which then has no balance
    # itself, so the test for an empty one fails.
    before = np.maximum.accumulate(np.where(unknown, 0, periods), axis=1)
    after = np.minimum.accumulate(np.where(unknown, last, periods)[:, ::-1], axis=1)[:, ::-1]
    not_zero = np.cumsum(unknown & (quantity[rows] != 0), axis=1, dtype=np.int32)

    def at(values: npt.NDArray[np.generic], index: npt.NDArray[np.int32]) -> npt.NDArray[np.generic]:
        return np.take_along_axis(values, index, axis=1)

    ends_empty = np.isin(at(codes, before), (OUT_OF_STOCK, RAN_OUT))
    starts_empty = np.isin(at(codes, after), (OUT_OF_STOCK, RESTOCKED))
    between = unknown & ends_empty & starts_empty
    gaps[rows] = between & (at(not_zero, before) == at(not_zero, after))
    return gaps


def with_stockouts(panel: Panel, found: Mask) -> Panel:
    """A copy of `panel` with the `found` periods censored."""
    return replace(panel, state=np.where(found, CENSORED, panel.state).astype(np.int8))


def mark_stockouts(recorded: Panel, settings: CleansingSettings | None = None) -> tuple[Panel, Classification, Mask]:
    """`recorded` with the stockouts that its own `stock` finds censored, its classes after that, and which periods
    were found. A panel without stock comes back as it is."""
    if recorded.stock is None:
        return recorded, classify(recorded), np.zeros(recorded.state.shape, dtype=np.bool_)
    found = find_stockouts(recorded, recorded.stock, settings, recorded.not_sold)
    marked = with_stockouts(recorded, found) if found.any() else recorded
    return marked, classify(marked), found


def _end(panel: Panel) -> np.datetime64:
    """The day after the last period."""
    end: np.datetime64 = panel.periods[-1]
    if panel.bucket == "month":
        end = (end.astype("datetime64[M]") + 1).astype("datetime64[D]")
    else:
        end = end + _NEXT[panel.bucket]
    return end


def _day(value: np.datetime64) -> date:
    day: date = value.astype("datetime64[D]").item()
    return day
