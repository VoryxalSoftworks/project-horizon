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
