"""The calendar features of a panel's series, known ahead of time (#27): what a global model reads for the
periods it learns from and the periods it forecasts.

They come from the run's `calendar_features` table (`horizon.ml.calendar.features`), from the panel's first period to
the last of the forecast's horizon, and hold only the events known at the run's as-of date. Series that share a
location share a group, so memory follows the locations, not the series.
"""

from __future__ import annotations

import numpy as np
import pyarrow as pa

from horizon.ml.calendar.explained import LOCATION
from horizon.ml.calendar.features import feature_names
from horizon.ml.panel import AheadFeatures, Panel, periods_after


def known_ahead(calendar: pa.Table, panel: Panel, horizon: int) -> AheadFeatures:
    """The features of every series of `panel`, on the axis of its periods and the `horizon` after them (none for a
    backtest, whose forecasts are inside the panel). A period
    or a location the calendar lacks is NaN. Raises `ValueError` for a calendar without the feature columns."""
    names = feature_names()
    if missing := [name for name in (LOCATION, "period", *names) if name not in calendar.column_names]:
        raise ValueError(f"the calendar lacks {missing}")
    axis = np.asarray(panel.periods, dtype="datetime64[D]")
    if horizon:
        axis = np.concatenate([axis, periods_after(panel.bucket, panel.periods[-1], horizon)])
    count = panel.series.num_rows
    of_series = panel.series.column(LOCATION).to_pylist() if LOCATION in panel.series.column_names else [None] * count
    locations = calendar.column(LOCATION).to_pylist()
    days = np.asarray(calendar.column("period").to_numpy(zero_copy_only=False), dtype="datetime64[D]")
    table = np.column_stack(
        [np.asarray(calendar.column(name).to_numpy(zero_copy_only=False), dtype=np.float32) for name in names]
    ).reshape(calendar.num_rows, len(names))
    spans: dict[str | None, tuple[int, int]] = {}
    for row, location in enumerate(locations):  # rows are by location, then period
        first, _ = spans.get(location, (row, row))
        spans[location] = (first, row + 1)
    groups: dict[str | None, int] = {}
    group = np.empty(count, dtype=np.int64)
    for series, location in enumerate(of_series):
        group[series] = groups.setdefault(location, len(groups))
    values = np.full((len(groups), len(axis), len(names)), np.nan, dtype=np.float32)
    for location, number in groups.items():
        if (span := spans.get(location)) is None:
            continue
        own = days[span[0] : span[1]]
        at = np.searchsorted(own, axis)
        match = (at < own.size) & (own[np.minimum(at, own.size - 1)] == axis)
        values[number, match] = table[span[0] + at[match]]
    return AheadFeatures(names, group, values)
