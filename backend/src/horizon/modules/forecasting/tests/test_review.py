from __future__ import annotations

from datetime import date

import numpy as np
import pytest

from horizon.ml.baselines import seasonal_naive as backtest_benchmark
from horizon.ml.panel import SEASON_LENGTH as PANEL_SEASONS
from horizon.modules.forecasting.domain.review import SEASON_LENGTH, history_start, seasonal_naive, step


def test_the_season_lengths_are_the_backtests() -> None:
    assert SEASON_LENGTH == PANEL_SEASONS


@pytest.mark.parametrize("seed", range(40))
def test_seasonal_naive_is_the_backtests_benchmark_for_one_series(seed: int) -> None:
    rng = np.random.default_rng(seed)
    length = int(rng.integers(1, 40))
    values = rng.integers(0, 30, length).astype(float)
    values[rng.random(length) < 0.25] = np.nan  # unknown periods
    if np.isnan(values).all():
        values[-1] = 3.0
    season, horizon = int(rng.integers(2, 13)), int(rng.integers(1, 20))

    expected = backtest_benchmark(values[None, :], horizon=horizon, season_length=season, quantiles=[0.5]).point[0]
    ours = seasonal_naive([None if np.isnan(v) else float(v) for v in values], horizon, season)

    assert ours == pytest.approx(list(expected))


def test_seasonal_naive_repeats_the_value_one_season_back() -> None:
    history = [float(n) for n in range(1, 9)]  # two seasons of four

    assert seasonal_naive(history, 6, 4) == [5.0, 6.0, 7.0, 8.0, 5.0, 6.0]
    assert seasonal_naive([None, 2.0, 3.0], 2, 4) == [3.0, 3.0]  # not longer than a season: the last value
    assert seasonal_naive([None, None], 2, 4) == [None, None]


def test_periods_step_by_their_bucket() -> None:
    assert step(date(2026, 12, 14), 2, "week") == date(2026, 12, 28)
    assert step(date(2026, 11, 1), 3, "month") == date(2027, 2, 1)
    assert step(date(2026, 1, 1), -1, "month") == date(2025, 12, 1)
    assert history_start(date(2026, 12, 14), "week", 13) == step(date(2026, 12, 14), -156, "week")
    assert history_start(date(2026, 12, 1), "month", 24) == date(2022, 12, 1)  # 2 x 24 > 36
