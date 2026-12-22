"""Stockouts found from inventory (04-forecasting-engine §4, issue #230).

A tenant's file marks the periods it knows were limited by a stockout as `censored`. Inventory finds the others:
an observed period in which the item had no stock on hand and sold less than its expected demand (§4.1) is
treated as censored too, for classification and for cleansing. The stored history never changes; the panel that
classification and cleansing see is a copy with those periods marked.

A balance belongs to the period that contains its date, and only balances inside the panel's periods count: a
panel ends at its as-of date, so nothing found here can have seen a later balance. When the grain has a location
a series uses the stock of its item there; without one its item is out of stock only when no location has any.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import date
from functools import cache

import numpy as np
import numpy.typing as npt
import pyarrow as pa
import pyarrow.compute as pc

from horizon.ml.classification import Classification, classify
from horizon.ml.cleansing import CleansingSettings, expected_demand
from horizon.ml.panel import CENSORED, OBSERVED, Panel

NO_BALANCE, IN_STOCK, OUT_OF_STOCK = 0, 1, 2  # by precedence: one empty balance makes a period out of stock
Stock = npt.NDArray[np.int8]
Mask = npt.NDArray[np.bool_]
_INDEX = "__series"
_NEXT = {"day": np.timedelta64(1, "D"), "week": np.timedelta64(7, "D")}


class StockBuilder:
    """Collects canonical `inventory_snapshot` tables, one file at a time, into a matrix shaped like `panel`."""

    def __init__(self, panel: Panel) -> None:
        self._keys = ["item_code", "location_code"] if "location_code" in panel.series.column_names else ["item_code"]
        index = pa.array(np.arange(panel.series.num_rows, dtype=np.int64))
        self._series = panel.series.select(self._keys).append_column(_INDEX, index)
        self._periods = panel.periods
        last = panel.periods[-1]
        if panel.bucket == "month":
            end = (last.astype("datetime64[M]") + 1).astype("datetime64[D]")
        else:
            end = last + _NEXT[panel.bucket]
        self._first, self._end = _day(panel.periods[0]), _day(end)
        self._stock: Stock = np.full(panel.quantity.shape, NO_BALANCE, dtype=np.int8)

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
        codes = np.where(empty, OUT_OF_STOCK, IN_STOCK).astype(np.int8)
        np.maximum.at(self._stock, (series, period), codes)

    def build(self) -> Stock:
        return self._stock


def find_stockouts(
    panel: Panel, classes: Callable[[], Classification], stock: Stock, settings: CleansingSettings | None = None
) -> Mask:
    """The observed periods with no stock on hand that sold less than their expected demand. `classes` gives those
    of `panel` as recorded, asked for only when a period had no stock. With stockout corrections turned off there
    are none: a period would be censored and never filled."""
    candidates: Mask = (panel.state == OBSERVED) & np.isfinite(panel.quantity) & (stock == OUT_OF_STOCK)
    if not (settings or CleansingSettings()).stockouts:
        candidates[:] = False
    if not candidates.any():
        return candidates
    expected = expected_demand(panel, classes(), settings)
    with np.errstate(invalid="ignore"):
        below: Mask = panel.quantity < expected
    return candidates & below


def with_stockouts(panel: Panel, found: Mask) -> Panel:
    """A copy of `panel` with the `found` periods censored."""
    return replace(panel, state=np.where(found, CENSORED, panel.state).astype(np.int8))


def mark_stockouts(recorded: Panel, settings: CleansingSettings | None = None) -> tuple[Panel, Classification, Mask]:
    """`recorded` with the stockouts that its own `stock` finds censored, its classes after that, and which periods
    were found. A panel without stock comes back as it is."""
    recorded_classes = cache(lambda: classify(recorded))  # at most once, and only when needed
    if recorded.stock is None:
        return recorded, recorded_classes(), np.zeros(recorded.state.shape, dtype=np.bool_)
    found = find_stockouts(recorded, recorded_classes, recorded.stock, settings)
    if not found.any():
        return recorded, recorded_classes(), found
    marked = with_stockouts(recorded, found)
    return marked, classify(marked), found


def _day(value: np.datetime64) -> date:
    day: date = value.astype("datetime64[D]").item()
    return day
