"""ETS and TSB, the first challengers to seasonal naive (04-forecasting-engine §5)."""

import pickle

import numpy as np
import pytest

from horizon.ml.challengers import CHALLENGERS, MIN_ETS_PERIODS, ets, tsb

QUANTILES = (0.1, 0.5, 0.9)
RNG = np.random.default_rng(7)
SMOOTH = np.maximum(20 + 5 * np.sin(np.arange(120) * 2 * np.pi / 52) + RNG.normal(0, 2, 120), 0)[None, :]
INTERMITTENT = np.where(RNG.random((1, 120)) < 0.2, RNG.poisson(4, (1, 120)), 0).astype(float)


@pytest.mark.parametrize("model", [ets, tsb])
def test_gives_ordered_non_negative_quantiles(model: object) -> None:
    history = np.vstack([SMOOTH, INTERMITTENT])
    forecast = model(history, horizon=13, season_length=52, quantiles=QUANTILES)  # type: ignore[operator]
    assert forecast.point.shape == (2, 13) and forecast.quantiles.shape == (2, 13, 3)
    assert np.isfinite(forecast.point).all() and (forecast.point >= 0).all()
    assert (forecast.quantiles >= 0).all() and (np.diff(forecast.quantiles, axis=2) >= 0).all()
    assert (forecast.quantiles[:, :, 0] < forecast.quantiles[:, :, 2]).any()  # an interval, not a point


def test_ets_follows_the_level_of_a_smooth_series() -> None:
    forecast = ets(SMOOTH, horizon=4, season_length=52, quantiles=QUANTILES)
    assert forecast.point[0] == pytest.approx(np.full(4, SMOOTH[0, -26:].mean()), rel=0.25)
    # The median is the point forecast: ETS errors are symmetric.
    assert forecast.quantiles[0, :, 1] == pytest.approx(forecast.point[0])


def test_tsb_forecasts_the_rate_of_an_intermittent_series() -> None:
    # Demand of 4 in one period out of 5: TSB forecasts the expected demand per period, near 0.8.
    history = np.tile([0.0, 0.0, 4.0, 0.0, 0.0], 30)[None, :]
    forecast = tsb(history, horizon=3, season_length=52, quantiles=QUANTILES)
    assert forecast.point[0] == pytest.approx([0.8] * 3, abs=0.15)


@pytest.mark.parametrize("model", [ets, tsb])
def test_unknown_periods_do_not_reach_the_model(model: object) -> None:
    # Unknown before launch and in the middle: the forecast is that of the known history, carried over the gap.
    known = SMOOTH[0, :60].copy()
    gapped = np.concatenate([np.full(10, np.nan), known])
    gapped[40:43] = np.nan
    filled = known.copy()
    filled[30:33] = filled[29]
    a = model(gapped[None, :], horizon=5, season_length=52, quantiles=QUANTILES)  # type: ignore[operator]
    b = model(filled[None, :], horizon=5, season_length=52, quantiles=QUANTILES)  # type: ignore[operator]
    assert a.point == pytest.approx(b.point)
    assert a.quantiles == pytest.approx(b.quantiles)


def test_a_series_too_short_for_ets_gets_its_mean() -> None:
    history = np.full((1, 20), np.nan)
    history[0, -(MIN_ETS_PERIODS - 1) :] = [2.0, 4.0, 6.0, 4.0, 2.0, 6.0, 4.0][: MIN_ETS_PERIODS - 1]
    forecast = ets(history, horizon=3, season_length=52, quantiles=QUANTILES)
    known = history[0, np.isfinite(history[0])]
    assert forecast.point[0] == pytest.approx([known.mean()] * 3)
    assert (np.diff(forecast.quantiles, axis=2) >= 0).all()


@pytest.mark.parametrize("model", [ets, tsb])
def test_a_series_of_zeros_is_forecast_zero(model: object) -> None:
    forecast = model(np.zeros((1, 30)), horizon=3, season_length=52, quantiles=QUANTILES)  # type: ignore[operator]
    assert not forecast.point.any() and not forecast.quantiles.any()


@pytest.mark.parametrize("model", [ets, tsb])
def test_a_series_with_one_known_period(model: object) -> None:
    history = np.array([[np.nan, np.nan, 3.0]])
    forecast = model(history, horizon=2, season_length=52, quantiles=QUANTILES)  # type: ignore[operator]
    assert forecast.point.tolist() == [[3.0, 3.0]]


def test_models_are_named_and_picklable() -> None:
    # Parts of the series may run in other processes (ml.backtest.Model).
    assert set(CHALLENGERS) == {"ets", "tsb"}
    for model in CHALLENGERS.values():
        assert pickle.loads(pickle.dumps(model)) is model  # noqa: S301 - made here


def test_needs_a_positive_horizon() -> None:
    with pytest.raises(ValueError, match="horizon"):
        ets(SMOOTH, horizon=0, season_length=52, quantiles=QUANTILES)
