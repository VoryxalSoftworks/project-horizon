"""Conformal calibration of the quantiles (04-forecasting-engine §9; #27)."""

from __future__ import annotations

import numpy as np

from horizon.ml import calibration
from horizon.ml.calibration import CLASS_CODES, MIN_CELLS, fit, residuals

QUANTILES = (0.1, 0.5, 0.9)


def too_narrow(series: int, lags: int, seed: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Quantiles of a model that is sure of itself: the recorded demand leaves its 80 % interval half the time."""
    rng = np.random.default_rng(seed)
    scale = rng.uniform(1, 20, series)
    recorded = 100 + scale[:, None] * rng.normal(0, 1, (series, lags))
    spread = 100 + scale[:, None, None] * np.array([-0.6, 0.0, 0.6])[None, None, :] * np.ones((series, lags, 3))
    return spread, recorded, scale


def coverage(spread: np.ndarray, recorded: np.ndarray) -> float:
    return float(((recorded >= spread[..., 0]) & (recorded <= spread[..., -1])).mean())


def test_shifts_from_the_rolling_origins_bring_the_interval_to_its_coverage() -> None:
    spread, recorded, scale = too_narrow(2000, 4, seed=1)
    classes = np.zeros(2000, dtype=np.int8)
    found = residuals(spread, recorded, np.ones_like(recorded, dtype=bool), scale, classes)
    shifts = fit(["m"], [[found]], QUANTILES, 4)
    assert coverage(spread, recorded) < 0.6

    later, outcome, later_scale = too_narrow(2000, 4, seed=2)  # what the holdout would see
    shifted = shifts.apply(np.zeros(2000, dtype=np.int64), classes, later, later_scale)

    assert 0.75 <= coverage(shifted, outcome) <= 0.85
    assert (shifted >= 0).all() and (np.diff(shifted, axis=2) >= 0).all()


def test_a_class_with_few_residuals_takes_the_shift_of_every_class() -> None:
    spread, recorded, scale = too_narrow(MIN_CELLS + 50, 2, seed=3)
    classes = np.zeros(len(scale), dtype=np.int8)
    classes[:10] = 2  # ten series: too few for a shift of their own
    found = residuals(spread, recorded, np.ones_like(recorded, dtype=bool), scale, classes)
    shifts = fit(["m"], [[found]], QUANTILES, 2)
    np.testing.assert_array_equal(shifts.shift[0, 2], shifts.shift[0, CLASS_CODES - 1])  # both pooled
    assert shifts.cells[0, 2, 0] == 10
    assert (shifts.shift[0, 0, :, 0] < 0).all() and (shifts.shift[0, 0, :, 2] > 0).all()  # the interval widens


def test_too_few_residuals_shift_nothing() -> None:
    spread, recorded, scale = too_narrow(20, 3, seed=4)
    found = residuals(spread, recorded, np.ones_like(recorded, dtype=bool), scale, np.zeros(20, dtype=np.int8))
    shifts = fit(["m"], [[found]], QUANTILES, 3)
    assert not shifts.shift.any()


def test_unscored_periods_and_series_without_a_scale_are_left_out() -> None:
    spread, recorded, scale = too_narrow(5, 3, seed=5)
    scored = np.ones_like(recorded, dtype=bool)
    scored[0, 1] = False
    recorded[1, 2] = np.nan
    scale[2] = np.nan
    found = residuals(spread, recorded, scored, scale, np.zeros(5, dtype=np.int8))
    assert len(found.lag) == 15 - 1 - 1 - 3


def test_a_series_without_a_scale_keeps_its_quantiles() -> None:
    shifts = calibration.Calibration(("m",), QUANTILES, np.ones((1, CLASS_CODES, 2, 3)), np.zeros((1, CLASS_CODES, 2)))
    spread = np.ones((2, 2, 3))
    shifted = shifts.apply(np.zeros(2, dtype=np.int64), np.zeros(2, dtype=np.int8), spread, np.array([np.nan, 2.0]))
    np.testing.assert_array_equal(shifted[0], spread[0])
    np.testing.assert_array_equal(shifted[1], spread[1] + 2.0)


def test_lags_past_the_calibrated_ones_take_the_last_shift() -> None:
    shift = np.zeros((1, CLASS_CODES, 2, 3))
    shift[..., 1, :] = 1.0
    shifts = calibration.Calibration(("m",), QUANTILES, shift, np.zeros((1, CLASS_CODES, 2)))
    shifted = shifts.apply(np.zeros(1, dtype=np.int64), np.zeros(1, dtype=np.int8), np.ones((1, 4, 3)), np.ones(1))
    np.testing.assert_array_equal(shifted[0, :, 0], [1, 2, 2, 2])


def test_models_fitted_alone_combine_in_their_order() -> None:
    spread, recorded, scale = too_narrow(MIN_CELLS + 10, 2, seed=6)
    found = residuals(spread, recorded, np.ones_like(recorded, dtype=bool), scale, np.zeros(len(scale), dtype=np.int8))
    one = fit(["a"], [[found]], QUANTILES, 2)
    both = calibration.combine([one, fit(["b"], [[]], QUANTILES, 2)])
    assert both.models == ("a", "b")
    np.testing.assert_array_equal(both.shift[0], fit(["a", "b"], [[found], []], QUANTILES, 2).shift[0])
    assert not both.shift[1].any()
