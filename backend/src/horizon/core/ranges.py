"""The range of a group of series, from the errors of its series (04-forecasting-engine §9; #401).

A run stores, for each series, the errors of its backtest: one per rolling origin and lag, in that order, the same
for every series. The errors of a group are the sums of its series' errors at the same origin and lag, so what goes
wrong in many series at once stays wide, and what cancels between them cancels. The ranges of the series are never
summed.

Standard library only: the API and the planning grid use it, and their image has no `ml` dependency group.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

DECIMALS = 6  # the store adds the errors in any order, which moves their last bits: the same run must read the same


def group_range(
    forecast: Sequence[float], errors: Sequence[float | None], levels: Sequence[float]
) -> list[tuple[float, ...]] | None:
    """The quantiles at `levels` of each period of `forecast` (the sums of the series' forecasts), from the summed
    `errors` of the same series; None among them where none of the series was scored, as before they were sold. None
    when there are too few errors for one of the levels: a group of new series has no range, not one without width.

    A level below one half takes the k-th lowest error with k = floor((n + 1) × level), the conformal rule for a
    finite sample, and one above it the k-th highest. Every period takes the same errors: with a few origins, those of
    one lag alone would be too few."""
    ordered = sorted(error for error in errors if error is not None)
    shifts = []
    for level in levels:
        shift = _quantile(ordered, level)
        if shift is None:
            return None
        shifts.append(shift)
    return [tuple(round(max(point + shift, 0.0), DECIMALS) for shift in shifts) for point in forecast]


def _quantile(ordered: Sequence[float], level: float) -> float | None:
    count = len(ordered)
    if not count:
        return None
    if level == 0.5:
        return (ordered[(count - 1) // 2] + ordered[count // 2]) / 2
    tail = min(level, 1 - level)
    rank = math.floor(round((count + 1) * tail, 9))  # 10 × (1 - 0.9) is a little under 1
    if rank < 1:
        return None
    return ordered[rank - 1] if level < 0.5 else ordered[count - rank]
