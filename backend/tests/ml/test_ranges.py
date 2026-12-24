"""The range of a group of series, from the errors of its series at the same origin and week (issue #401)."""

from __future__ import annotations

import subprocess  # noqa: S404 - its own interpreter
import sys

import numpy as np
import pytest
from test_backtest import CLEANSING, SETTINGS, random_panel

from horizon.core.ranges import group_range
from horizon.ml import backtest as bt
from horizon.ml import selection as sel
from horizon.ml.challengers import croston, mean, naive

LEVELS = (0.1, 0.5, 0.9)
ZOO = bt.with_benchmark({"mean": mean, "naive": naive, "croston": croston})


def test_the_bounds_worked_by_hand() -> None:
    ordered = [float(value) for value in range(-26, 27) if value]  # 52: the 5th from each end is 22 away
    errors = ordered[1::2] + ordered[::2]
    assert group_range([100.0, 10.0], errors, LEVELS) == [(78.0, 100.0, 122.0), (0.0, 10.0, 32.0)]  # never below zero
    # 9 errors: the first from each end; the median of an odd number is one of them
    assert group_range([10.0], [3, -4, 0, 1, 2, -1, -2, 5, -3], LEVELS) == [(6.0, 10.0, 15.0)]


def test_ranges_need_no_library_that_the_api_image_lacks() -> None:
    code = "import sys, horizon.core.ranges; print(sorted({'numpy', 'pyarrow', 'polars', 'pandas'} & set(sys.modules)))"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)  # noqa: S603
    assert done.stdout.strip() == "[]"


def test_too_few_errors_give_no_range() -> None:
    assert group_range([10.0], [0.0] * 8, LEVELS) is None
    assert group_range([10.0], [], (0.5,)) is None
    assert group_range([10.0], [0.0] * 8, (0.2, 0.5)) is not None


def test_a_group_that_was_never_scored_has_no_range() -> None:
    assert group_range([100.0], [None] * 52, LEVELS) is None  # not one without width: nothing is known
    assert group_range([100.0], [None] * 44 + [1.0] * 8, LEVELS) is None
    assert group_range([100.0], [None] * 43 + [1.0] * 9, LEVELS) == [(101.0, 101.0, 101.0)]


def test_the_order_that_errors_were_added_in_does_not_change_a_range() -> None:
    one, other = 0.1 + 0.2 + 0.3, 0.3 + 0.2 + 0.1
    assert one != other
    assert group_range([1.0], [one] * 9, LEVELS) == group_range([1.0], [other] * 9, LEVELS)


def test_errors_that_cancel_across_series_narrow_the_range_and_shared_ones_do_not() -> None:
    rng = np.random.default_rng(5)
    shared = np.tile(rng.normal(size=52), (100, 1))
    own = rng.normal(size=(100, 52))

    def width(errors: np.ndarray) -> float:
        found = group_range([1e6], errors.sum(axis=0).tolist(), LEVELS)
        assert found is not None
        return found[0][2] - found[0][0]

    alone = width(shared[:1])
    assert width(shared) == pytest.approx(100 * alone, rel=1e-4)
    assert width(own) < 20 * alone


def test_errors_use_weights_learned_without_their_origin() -> None:
    whole = random_panel(series=60, periods=60)
    known = bt.before_holdout(whole, SETTINGS)
    scopes = bt.scopes_of(known, np.ones(60))
    rolling = [bt.forecast_origin(known, cut, SETTINGS, ZOO, CLEANSING) for cut in SETTINGS.rolling_cuts(60)]
    without = sel.weights_without(known, rolling, scopes, SETTINGS, sel.choose_top_k)
    errors = sel.errors_by_series(rolling, without, 60)
    lags = SETTINGS.horizon
    assert errors.shape == (60, SETTINGS.origins * lags)

    checked = 0
    for number, origin in enumerate(rolling):
        for row, series in enumerate(origin.series):
            for lag in range(lags):
                found = errors[series, number * lags + lag]
                if not origin.scored[row, lag] or not origin.scale[row] > 0:
                    assert np.isnan(found)  # not zero: nothing was measured
                    continue
                point = sum(without[number][series, k] * origin.point[k, row, lag] for k in range(len(ZOO)))
                assert found == pytest.approx((origin.recorded[row, lag] - point) / origin.scale[row])
                checked += 1
    assert checked > 100


def test_a_groups_errors_are_the_sum_of_its_series_errors_at_the_same_origin_and_week() -> None:
    whole = random_panel(series=60, periods=60)
    known = bt.before_holdout(whole, SETTINGS)
    scopes = bt.scopes_of(known, np.ones(60))
    rolling = [bt.forecast_origin(known, cut, SETTINGS, ZOO, CLEANSING) for cut in SETTINGS.rolling_cuts(60)]
    without = sel.weights_without(known, rolling, scopes, SETTINGS, sel.choose_top_k)
    errors = sel.errors_by_series(rolling, without, 60)
    origin = rolling[1]
    unit = np.zeros(60)
    unit[origin.series] = np.where(origin.scale > 0, origin.scale, 0)  # back in units of demand
    group = np.arange(60) % 3 == 0
    summed = np.nansum((errors * unit[:, None])[group], axis=0)[SETTINGS.horizon : 2 * SETTINGS.horizon]
    rows = group[origin.series] & (origin.scale > 0)
    average = sel.blend(origin.point, without[1][origin.series])
    missed = np.where(origin.scored, np.nan_to_num(origin.recorded) - average, 0.0)
    np.testing.assert_allclose(summed, missed[rows].sum(axis=0))
