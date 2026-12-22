"""The challengers to seasonal naive (04-forecasting-engine §5)."""

import pickle

import numpy as np
import pytest

from horizon.ml import challengers
from horizon.ml.challengers import (
    CHALLENGERS,
    MIN_ETS_PERIODS,
    MODELS,
    WINDOW,
    adida,
    arima,
    croston,
    drift,
    ets,
    mean,
    naive,
    sba,
    theta,
    tsb,
    window_mean,
)

QUANTILES = (0.1, 0.5, 0.9)
RNG = np.random.default_rng(7)
SMOOTH = np.maximum(20 + 5 * np.sin(np.arange(120) * 2 * np.pi / 52) + RNG.normal(0, 2, 120), 0)[None, :]
INTERMITTENT = np.where(RNG.random((1, 120)) < 0.2, RNG.poisson(4, (1, 120)), 0).astype(float)


@pytest.mark.parametrize("model", [ets, tsb, croston, sba, adida, theta, naive, drift, mean, window_mean, arima])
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


def test_ets_quantiles_are_its_prediction_interval() -> None:
    # p10 and p90 are the bounds of the 80 % interval, p25 and p75 of the 50 % one, around the point.
    quantiles = (0.1, 0.25, 0.5, 0.75, 0.9)
    forecast = ets(SMOOTH, horizon=4, season_length=52, quantiles=quantiles)
    p10, p25, p50, p75, p90 = (forecast.quantiles[0, :, i] for i in range(5))
    assert (p10 < p25).all() and (p25 < p50).all() and (p50 < p75).all() and (p75 < p90).all()
    assert p50 == pytest.approx(forecast.point[0])
    assert (p90 - p50) == pytest.approx(p50 - p10)  # a symmetric interval, unclipped this far from zero


def test_interval_levels_are_whole_percents() -> None:
    assert (challengers._level(0.1), challengers._level(0.9), challengers._level(0.25)) == (80, 80, 50)
    with pytest.raises(ValueError, match="whole percents"):
        challengers._level(0.1234)


@pytest.mark.parametrize("failure", ["raises", "nan"])
def test_a_series_the_model_cannot_fit_gets_its_mean(monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    class Broken:
        def __init__(self, **_: object) -> None:
            pass

        def forecast(self, y: np.ndarray, h: int, **_: object) -> dict[str, np.ndarray]:
            if failure == "raises":
                raise ValueError("cannot fit")
            return {"mean": np.full(h, np.nan), "lo-80": np.full(h, np.nan), "hi-80": np.full(h, np.nan)}

    monkeypatch.setattr(challengers, "AutoETS", Broken)
    forecast = ets(np.vstack([SMOOTH, SMOOTH * 2]), horizon=3, season_length=52, quantiles=QUANTILES)
    assert forecast.point[:, 0] == pytest.approx([SMOOTH.mean(), 2 * SMOOTH.mean()])
    assert np.isfinite(forecast.quantiles).all()


def test_tsb_median_is_below_its_point_on_intermittent_demand() -> None:
    # Documented: TSB's quantiles shift its point by residual quantiles, and the median residual of an
    # intermittent series is negative (most periods sell nothing).
    forecast = tsb(INTERMITTENT, horizon=3, season_length=52, quantiles=QUANTILES)
    assert (forecast.quantiles[0, :, 1] < forecast.point[0]).all()


def test_tsb_forecasts_the_rate_of_an_intermittent_series() -> None:
    # Demand of 4 in one period out of 5: TSB forecasts the expected demand per period, near 0.8.
    history = np.tile([0.0, 0.0, 4.0, 0.0, 0.0], 30)[None, :]
    forecast = tsb(history, horizon=3, season_length=52, quantiles=QUANTILES)
    assert forecast.point[0] == pytest.approx([0.8] * 3, abs=0.15)


@pytest.mark.parametrize("model", [ets, tsb, croston, sba, adida, theta, naive, drift, mean, window_mean, arima])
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


@pytest.mark.parametrize("model", [ets, tsb, croston, sba, adida, theta, naive, drift, mean, window_mean, arima])
def test_a_series_of_zeros_is_forecast_zero(model: object) -> None:
    forecast = model(np.zeros((1, 30)), horizon=3, season_length=52, quantiles=QUANTILES)  # type: ignore[operator]
    assert not forecast.point.any() and not forecast.quantiles.any()


@pytest.mark.parametrize("model", [ets, tsb, croston, sba, adida, theta, naive, drift, mean, window_mean, arima])
def test_a_series_with_one_known_period(model: object) -> None:
    history = np.array([[np.nan, np.nan, 3.0]])
    forecast = model(history, horizon=2, season_length=52, quantiles=QUANTILES)  # type: ignore[operator]
    assert forecast.point.tolist() == [[3.0, 3.0]]


def test_models_are_named_and_picklable() -> None:
    # Parts of the series may run in other processes (ml.backtest.Model); a global model runs in this one.
    assert set(CHALLENGERS) == {
        "ets",
        "tsb",
        "croston",
        "sba",
        "adida",
        "theta",
        "naive",
        "drift",
        "mean",
        "window_mean",
        "lgbm",
    }
    assert set(MODELS) == {*CHALLENGERS, "arima"}  # a run computes ARIMA only when it names it
    for model in MODELS.values():
        assert pickle.loads(pickle.dumps(model)) == model  # noqa: S301 - made here


def test_needs_a_positive_horizon() -> None:
    with pytest.raises(ValueError, match="horizon"):
        ets(SMOOTH, horizon=0, season_length=52, quantiles=QUANTILES)


@pytest.mark.parametrize("model", [tsb, croston, sba, adida])
def test_the_median_of_an_intermittent_series_sits_below_its_point(model: object) -> None:
    forecast = model(INTERMITTENT, horizon=3, season_length=52, quantiles=QUANTILES)  # type: ignore[operator]
    assert (forecast.quantiles[0, :, 1] < forecast.point[0]).all()


@pytest.mark.parametrize(("model", "rate"), [(croston, 0.8), (sba, 0.8 * (1 - 0.1 / 2)), (adida, 0.8)])
def test_the_intermittent_models_forecast_the_rate_of_demand(model: object, rate: float) -> None:
    # Demand of 4 in one period out of 5. Croston forecasts size over interval, 4 / 5; SBA scales it down by
    # 1 - alpha / 2 (alpha 0.1) to remove Croston's bias; ADIDA spreads the demand of each block evenly.
    history = np.tile([0.0, 0.0, 4.0, 0.0, 0.0], 30)[None, :]
    forecast = model(history, horizon=3, season_length=52, quantiles=QUANTILES)  # type: ignore[operator]
    assert forecast.point[0] == pytest.approx([rate] * 3, abs=0.05)


def test_sba_is_below_croston() -> None:
    a = croston(INTERMITTENT, horizon=3, season_length=52, quantiles=QUANTILES)
    b = sba(INTERMITTENT, horizon=3, season_length=52, quantiles=QUANTILES)
    assert (b.point < a.point).all()


SEASONAL = np.tile(np.concatenate([np.full(26, 10.0), np.full(26, 30.0)]), 3)[None, :] + RNG.normal(0, 0.5, (1, 156))


def test_theta_carries_the_yearly_season() -> None:
    # Low half a year, high the other half: after a high half, Theta forecasts the low weeks low.
    forecast = theta(SEASONAL, horizon=13, season_length=52, quantiles=QUANTILES)
    assert forecast.point[0] == pytest.approx(np.full(13, 10.0), abs=2.0)


def test_theta_on_less_than_two_seasons_has_no_season() -> None:
    forecast = theta(SEASONAL[:, :80], horizon=13, season_length=52, quantiles=QUANTILES)
    assert np.ptp(forecast.point[0]) < 2.0  # a level, not the season


def test_naive_repeats_the_last_value_and_widens_with_the_lead() -> None:
    forecast = naive(SMOOTH, horizon=4, season_length=52, quantiles=QUANTILES)
    assert forecast.point[0] == pytest.approx(np.full(4, SMOOTH[0, -1]))
    width = forecast.quantiles[0, :, 2] - forecast.quantiles[0, :, 0]
    assert (np.diff(width) > 0).all()


def test_drift_follows_a_trend() -> None:
    trend = (10 + 2.0 * np.arange(60))[None, :]
    forecast = drift(trend, horizon=3, season_length=52, quantiles=QUANTILES)
    assert forecast.point[0] == pytest.approx(trend[0, -1] + 2.0 * np.arange(1, 4))


def test_mean_and_window_mean() -> None:
    assert mean(SMOOTH, horizon=2, season_length=52, quantiles=QUANTILES).point[0] == pytest.approx([SMOOTH.mean()] * 2)
    recent = window_mean(SMOOTH, horizon=2, season_length=52, quantiles=QUANTILES)
    assert recent.point[0] == pytest.approx([SMOOTH[0, -WINDOW:].mean()] * 2)


def test_window_mean_quantiles_are_its_one_step_errors() -> None:
    history = np.tile([10.0, 20.0], 30)[None, :]  # the mean of 13 alternating periods misses by about 5
    forecast = window_mean(history, horizon=1, season_length=52, quantiles=QUANTILES)
    p10, p50, p90 = forecast.quantiles[0, 0]
    assert p50 == pytest.approx(forecast.point[0, 0])
    assert p10 <= p50 <= p90  # two error values, about -5 and +5: the median is one of them
    assert p90 - p10 == pytest.approx(10, abs=1.0)


def test_window_mean_quantiles_bracket_the_point_on_a_trend() -> None:
    rising = np.arange(1.0, 41.0)[None, :]  # every error is positive: centred, they still bracket the point
    p10, p50, p90 = window_mean(rising, horizon=1, season_length=52, quantiles=QUANTILES).quantiles[0, 0]
    assert p10 <= p50 <= p90
    assert p50 == pytest.approx(rising[0, -WINDOW:].mean())


def test_arima_follows_an_autoregressive_series() -> None:
    values = np.empty(150)
    values[0] = 50.0
    noise = np.random.default_rng(3).normal(0, 1, 150)
    for t in range(1, 150):
        values[t] = 50 + 0.4 * (values[t - 1] - 50) + noise[t]  # back to 50 quickly: no unit root
    values[-1] = 60.0  # far above the mean the series goes back to
    forecast = arima(values[None, :], horizon=10, season_length=52, quantiles=QUANTILES)
    assert 50 < forecast.point[0, 0] < 60
    assert abs(forecast.point[0, -1] - 50) < abs(forecast.point[0, 0] - 50)  # back towards 50
