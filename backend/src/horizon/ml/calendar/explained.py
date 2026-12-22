"""Which periods of a panel a known event explains (#231): the calendar features that cleansing reads.

A period is explained for a series when its location has, in the period, a holiday of any kind, a commercial date,
or days of a tenant event that raises demand (`holiday`, `promotion`, `campaign`). A `closure` or `other` event
explains no peak. The features come from the run's `calendar_features` table (`horizon.ml.calendar.features`),
which holds only the events known at the run's as-of date.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import numpy.typing as npt
import pyarrow as pa

from horizon.ml.calendar import COMMERCIAL_DATES, KINDS
from horizon.ml.panel import Panel

PEAK_EVENTS = ("holiday", "promotion", "campaign")
# Feature column -> the name the run's results give it.
EXPLAINING: dict[str, str] = {
    **{f"holidays_{kind}": f"{kind}_holiday" for kind in KINDS},
    **{f"{name}_in_period": name for name in COMMERCIAL_DATES},
    **{f"event_days_{kind}": kind for kind in PEAK_EVENTS},
}
LOCATION = "location_code"


@dataclass(frozen=True, slots=True)
class Explained:
    """`mask` is the panel's explained periods; `names` gives what explains one of them."""

    mask: npt.NDArray[np.bool_]
    _rows: npt.NDArray[np.int64]  # (series, periods): the calendar row of each cell
    _flags: npt.NDArray[np.bool_]  # (calendar rows, EXPLAINING)

    def names(self, series: int, period: int) -> str | None:
        flags = self._flags[self._rows[series, period]]
        found = [name for name, on in zip(EXPLAINING.values(), flags, strict=True) if on]
        return ", ".join(found) or None


def explained(calendar: pa.Table, panel: Panel) -> Explained:
    """The periods of `panel` that `calendar` explains. A series whose location, or period, the calendar lacks has
    none explained. Raises `ValueError` for a calendar without the columns cleansing reads."""
    if missing := [name for name in (LOCATION, "period", *EXPLAINING) if name not in calendar.column_names]:
        raise ValueError(f"the calendar lacks {missing}")
    count, periods = panel.quantity.shape
    flags = np.column_stack(
        [np.asarray(calendar.column(name).to_numpy(zero_copy_only=False)) > 0 for name in EXPLAINING]
    ).reshape(calendar.num_rows, len(EXPLAINING))
    # One extra row, never explained, for the cells the calendar lacks.
    flags = np.vstack([flags, np.zeros((1, len(EXPLAINING)), dtype=bool)])
    none = calendar.num_rows
    locations = calendar.column(LOCATION).to_pylist()
    days = np.asarray(calendar.column("period").to_numpy(zero_copy_only=False), dtype="datetime64[D]")
    first_row: dict[str | None, int] = {}
    for row, location in enumerate(locations):  # rows are by location, then period
        first_row.setdefault(location, row)
    of_series = panel.series.column(LOCATION).to_pylist() if LOCATION in panel.series.column_names else [None] * count
    starts = np.asarray(panel.periods, dtype="datetime64[D]")
    rows = np.full((count, periods), none, dtype=np.int64)
    by_location: dict[str | None, npt.NDArray[np.int64]] = {}
    for series, location in enumerate(of_series):
        found = by_location.get(location)
        if found is None:
            found = np.full(periods, none, dtype=np.int64)
            if (first := first_row.get(location)) is not None:
                end = first
                while end < none and locations[end] == location:
                    end += 1
                own = days[first:end]
                at = np.searchsorted(own, starts)
                inside = at < own.size
                match = inside & (own[np.minimum(at, max(own.size - 1, 0))] == starts)
                found[match] = first + at[match]
            by_location[location] = found
        rows[series] = found
    explaining = flags.any(axis=1)
    return Explained(explaining[rows], rows, flags)
