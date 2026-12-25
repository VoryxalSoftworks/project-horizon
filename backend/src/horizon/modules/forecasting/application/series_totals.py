"""What the series of a snapshot were worth over some periods, by value or by quantity (04-forecasting-engine §6)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date

import numpy as np
import numpy.typing as npt
import pyarrow as pa
import pyarrow.compute as pc

from horizon.ml.panel import Periods

Vector = npt.NDArray[np.float64]


class SeriesTotals:
    """The recorded value and quantity of each series over some periods."""

    def __init__(self, keys: Sequence[str], periods: Periods) -> None:
        self._keys = list(keys)
        self._first, self._last = (pa.scalar(date.fromisoformat(str(day))) for day in (periods[0], periods[-1]))
        self._parts: list[pa.Table] = []

    def add(self, rows: pa.Table) -> None:
        day = rows.column("period_start")
        inside = rows.filter(pc.and_(pc.greater_equal(day, self._first), pc.less_equal(day, self._last)))
        if inside.num_rows:
            self._parts.append(self._sum(inside.select([*self._keys, "value", "quantity"])))

    def recorded(self, series: pa.Table) -> tuple[Vector, Vector, str]:
        """The value and the quantity of each of `series`, NaN where no row says, and which of the two tells what a
        series is worth: the quantity if no row has a value."""
        value: Vector = np.full(series.num_rows, np.nan)
        quantity = value.copy()
        if not self._parts:
            return value, quantity, "value"
        totals = self._sum(pa.concat_tables(self._parts))
        basis = "quantity" if totals.column("value").null_count == totals.num_rows else "value"
        numbered = series.append_column("__row", pa.array(np.arange(series.num_rows)))
        found = numbered.join(totals, keys=self._keys, join_type="inner")
        rows = found.column("__row").to_numpy()
        value[rows], quantity[rows] = found.column("value").to_numpy(), found.column("quantity").to_numpy()
        return value, quantity, basis

    def by_series(self, series: pa.Table) -> tuple[Vector, str, Vector | None]:
        """What each of `series` was worth, by which column (the quantity if no row has a value), and what one unit of
        it was worth: 0 where that is unknown, None by quantity."""
        value, quantity, basis = self.recorded(series)
        worth: Vector = np.nan_to_num(quantity if basis == "quantity" else value)
        if basis == "quantity" or not self._parts:
            return worth, basis, None
        quantity = np.nan_to_num(quantity)
        sold = (quantity > 0) & (worth > 0)
        return worth, basis, np.divide(worth, quantity, out=np.zeros_like(worth), where=sold)

    def _sum(self, rows: pa.Table) -> pa.Table:
        # On one thread: the order of a sum of floats changes its last bits, and a run must give the same result.
        summed = rows.group_by(self._keys, use_threads=False).aggregate([("value", "sum"), ("quantity", "sum")])
        return summed.select([*self._keys, "value_sum", "quantity_sum"]).rename_columns(
            [*self._keys, "value", "quantity"]
        )
