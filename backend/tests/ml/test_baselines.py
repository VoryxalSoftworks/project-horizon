"""Seasonal naive, the floor every model must beat (04-forecasting-engine §5)."""

import numpy as np
import pytest

from horizon.ml.baselines import seasonal_naive

QUANTILES = (0.1, 0.5, 0.9)


def test_repeats_the_last_season() -> None:
    history = np.array([[1.0, 2.0, 3.0, 4.0, 5.0, 6.0]])
    forecast = seasonal_naive(history, horizon=5, season_length=3, quantiles=QUANTILES)
    assert forecast.point.tolist() == [[4.0, 5.0, 6.0, 4.0, 5.0]]


def test_repeats_the_last_value_when_history_is_shorter_than_a_season() -> None:
    history = np.array([[1.0, 2.0]])
    forecast = seasonal_naive(history, horizon=3, season_length=52, quantiles=QUANTILES)
    assert forecast.point.tolist() == [[2.0, 2.0, 2.0]]


def test_quantiles_shift_the_point_by_in_sample_residual_quantiles() -> None:
    # Every lag-3 residual is 3, so every quantile is the point plus 3.
    history = np.array([[1.0, 2.0, 3.0, 4.0, 5.0, 6.0]])
    forecast = seasonal_naive(history, horizon=2, season_length=3, quantiles=QUANTILES)
    assert forecast.quantiles.shape == (1, 2, 3)
    assert forecast.quantiles[0, 0].tolist() == [7.0, 7.0, 7.0]


def test_quantiles_are_non_negative_and_ordered() -> None:
    history = np.array([[5.0, 0.0, 5.0, 0.0], [0.0, 9.0, 1.0, 4.0]])
    forecast = seasonal_naive(history, horizon=4, season_length=1, quantiles=QUANTILES)
    assert (forecast.quantiles >= 0).all()
    assert (np.diff(forecast.quantiles, axis=2) >= 0).all()
    # Residuals -5, 5, -5: the 0.1 quantile is -5 (clipped to 0), the 0.9 quantile is -5 + 0.8 x 10 = 3.
    assert forecast.quantiles[0, 0].tolist() == pytest.approx([0.0, 0.0, 3.0])


def test_needs_history() -> None:
    with pytest.raises(ValueError, match="history"):
        seasonal_naive(np.zeros((2, 0)), horizon=1, season_length=1, quantiles=QUANTILES)


def _before_gaps(history: np.ndarray, horizon: int, season_length: int) -> tuple[np.ndarray, np.ndarray]:
    """Seasonal naive as it was before it accepted unknown periods."""
    periods = history.shape[1]
    lag = season_length if periods > season_length else 1
    point = history[:, periods - lag + np.arange(horizon) % lag]
    residuals = history[:, lag:] - history[:, :-lag] if periods > lag else np.zeros((history.shape[0], 1))
    shift = np.quantile(residuals, np.asarray(QUANTILES), axis=1).T
    return point, np.maximum(point[:, :, None] + shift[:, None, :], 0.0)


@pytest.mark.parametrize("periods", [1, 2, 11, 12, 13, 40, 91])
def test_a_history_without_gaps_gives_what_it_always_gave(periods: int) -> None:
    history = np.random.default_rng(periods).gamma(2.0, 30.0, (200, periods))
    point, quantiles = _before_gaps(history, 17, 12)
    forecast = seasonal_naive(history, horizon=17, season_length=12, quantiles=QUANTILES)
    np.testing.assert_array_equal(forecast.point, point)
    np.testing.assert_array_equal(forecast.quantiles, quantiles)


def test_an_unknown_period_takes_the_season_before_or_the_last_known_value() -> None:
    nan = np.nan
    history = np.array(
        [
            [1.0, 2.0, 3.0, 4.0, nan, 6.0],  # the season before knows 2
            [nan, nan, 3.0, 4.0, nan, 6.0],  # known for longer than a season, but never at that position
            [nan, nan, nan, nan, 5.0, nan],  # not longer than a season: the last known value
            [nan] * 6,
        ]
    )
    forecast = seasonal_naive(history, horizon=3, season_length=3, quantiles=QUANTILES)
    np.testing.assert_array_equal(forecast.point, [[4, 2, 6], [4, 6, 6], [5, 5, 5], [nan] * 3])
    assert forecast.quantiles[2].tolist() == [[5.0] * 3] * 3


def test_a_period_of_returns_is_not_repeated_as_negative_demand() -> None:
    forecast = seasonal_naive(np.array([[5.0, 3.0, -40.0]]), horizon=2, season_length=52, quantiles=QUANTILES)
    assert forecast.point.tolist() == [[0.0, 0.0]] and (forecast.quantiles >= 0).all()


def test_a_late_launch_is_forecast_as_if_its_history_started_there() -> None:
    late = np.random.default_rng(1).gamma(2.0, 30.0, (20, 30))
    padded = np.concatenate([np.full((20, 25), np.nan), late], axis=1)
    alone = seasonal_naive(late, horizon=5, season_length=12, quantiles=QUANTILES)
    forecast = seasonal_naive(padded, horizon=5, season_length=12, quantiles=QUANTILES)
    np.testing.assert_array_equal(forecast.point, alone.point)
    np.testing.assert_array_equal(forecast.quantiles, alone.quantiles)
