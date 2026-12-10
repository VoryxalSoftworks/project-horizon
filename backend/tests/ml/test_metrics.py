"""Accuracy metrics against values computed by hand (04-forecasting-engine §6, testing-strategy §5)."""

import numpy as np
import pytest

from horizon.ml import metrics

ACTUAL = np.array([[1.0, 0.0, 3.0], [2.0, 2.0, 0.0]])
FORECAST = np.array([[2.0, 0.0, 1.0], [2.0, 1.0, 1.0]])


def test_wape_is_total_absolute_error_over_total_actuals() -> None:
    # |F - A| sums to 5, actuals to 8.
    assert metrics.wape(ACTUAL, FORECAST) == pytest.approx(5 / 8)


def test_wape_weights_each_series_by_its_value() -> None:
    # Series errors 3 and 2, actuals 4 and 4, prices 10 and 1: (30 + 2) / (40 + 4).
    assert metrics.wape(ACTUAL, FORECAST, weight=np.array([10.0, 1.0])) == pytest.approx(32 / 44)


def test_wape_is_not_an_average_of_per_series_wapes() -> None:
    actual = np.array([[1.0], [100.0]])
    forecast = np.array([[2.0], [100.0]])
    assert metrics.wape(actual, forecast) == pytest.approx(1 / 101)


def test_bias_is_total_error_over_total_actuals() -> None:
    # Errors F - A sum to -1.
    assert metrics.bias(ACTUAL, FORECAST) == pytest.approx(-1 / 8)


def test_a_scope_with_zero_actuals_has_no_wape_or_bias() -> None:
    actual = np.zeros((2, 2))
    forecast = np.array([[0.0, 2.0], [1.0, 0.0]])
    assert metrics.wape(actual, forecast) is None
    assert metrics.bias(actual, forecast) is None
    assert metrics.absolute_error(actual, forecast) == pytest.approx(3.0)
    assert metrics.share_forecast_above_zero(forecast) == pytest.approx(0.5)


def test_mase_scales_by_the_in_sample_seasonal_naive_error() -> None:
    history = np.array([[1.0, 2.0, 3.0, 4.0]])
    actual = np.array([[5.0, 6.0]])
    forecast = np.array([[4.0, 4.0]])
    # Lag-1 differences are all 1; mean absolute error is 1.5.
    assert metrics.mase(history, actual, forecast, season_length=1) == pytest.approx(1.5)
    # Lag-2 differences are all 2.
    assert metrics.mase(history, actual, forecast, season_length=2) == pytest.approx(0.75)


def test_mase_falls_back_to_lag_one_when_history_is_shorter_than_a_season() -> None:
    history = np.array([[1.0, 2.0, 3.0, 4.0]])
    actual = np.array([[5.0, 6.0]])
    forecast = np.array([[4.0, 4.0]])
    assert metrics.mase(history, actual, forecast, season_length=52) == pytest.approx(1.5)


def test_mase_skips_series_whose_history_never_changes() -> None:
    history = np.array([[1.0, 2.0, 3.0, 4.0], [3.0, 3.0, 3.0, 3.0]])
    actual = np.array([[5.0, 6.0], [3.0, 9.0]])
    forecast = np.array([[4.0, 4.0], [3.0, 3.0]])
    assert metrics.mase(history, actual, forecast, season_length=1) == pytest.approx(1.5)
    assert metrics.mase(history[1:], actual[1:], forecast[1:], season_length=1) is None


def test_pinball_loss_is_averaged_over_quantiles_and_scaled_by_actuals() -> None:
    actual = np.array([[10.0]])
    quantiles = np.array([[[8.0, 10.0, 13.0]]])
    # 0.1 x 2 = 0.2; 0; (1 - 0.9) x 3 = 0.3; each over the actual total of 10, then averaged.
    expected = (0.02 + 0.0 + 0.03) / 3
    assert metrics.pinball(actual, quantiles, (0.1, 0.5, 0.9)) == pytest.approx(expected)


def test_coverage_counts_actuals_inside_the_interval_inclusive() -> None:
    actual = np.array([[10.0, 11.0, 13.0]])
    lower = np.array([[8.0, 12.0, 8.0]])
    upper = np.array([[13.0, 15.0, 13.0]])
    assert metrics.coverage(actual, lower, upper) == pytest.approx(2 / 3)


def test_score_reports_every_metric_of_the_suite() -> None:
    history = np.array([[1.0, 2.0, 3.0, 4.0], [2.0, 4.0, 2.0, 4.0]])
    quantiles = np.stack([FORECAST - 1, FORECAST, FORECAST + 1], axis=2)
    scores = metrics.score(history, ACTUAL, FORECAST, quantiles, (0.1, 0.5, 0.9), weight=np.ones(2), season_length=1)
    assert set(scores) == {
        "wape",
        "bias",
        "mase",
        "pinball",
        "coverage_80",
        "absolute_error",
        "share_forecast_above_zero",
    }
    assert scores["wape"] == pytest.approx(5 / 8)


def test_score_needs_the_80_percent_interval() -> None:
    quantiles = np.stack([FORECAST, FORECAST], axis=2)
    with pytest.raises(ValueError, match="0.1 and 0.9"):
        metrics.score(ACTUAL, ACTUAL, FORECAST, quantiles, (0.2, 0.8), weight=np.ones(2), season_length=1)


def test_shapes_must_match() -> None:
    with pytest.raises(ValueError, match="shape"):
        metrics.wape(ACTUAL, FORECAST[:, :2])
