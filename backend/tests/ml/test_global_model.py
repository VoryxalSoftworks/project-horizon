"""The global LightGBM model (04-forecasting-engine §5, §5.1; #27)."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date

import numpy as np
import pyarrow as pa
import pytest

from horizon.ml import backtest as bt
from horizon.ml import cpus, global_model
from horizon.ml.backtest import GlobalInputs, GlobalModel
from horizon.ml.cleansing import CleansingSettings
from horizon.ml.global_model import frames, lgbm
from horizon.ml.metrics import Matrix
from horizon.ml.panel import MISSING, OBSERVED, AheadFeatures, Panel, complete_periods

QUANTILES = (0.1, 0.5, 0.9)
HORIZON = 13
PROMOTION = 17  # a promotion every 17 weeks: no season shows it, the calendar does


def demand(series: int = 300, periods: int = 160, seed: int = 1) -> tuple[Matrix, np.ndarray]:
    """Seasonal series that sell 2.5 times more in promotion weeks, and the promotion flag of every week."""
    rng = np.random.default_rng(seed)
    weeks = np.arange(periods + HORIZON)
    promotion = (weeks % PROMOTION == 0).astype(np.float32)
    level = rng.uniform(5, 50, (series, 1))
    values = level * (1 + 0.3 * np.sin(weeks * 2 * np.pi / 52)) * (1 + 1.5 * promotion)
    return np.maximum(values + rng.normal(0, 2, values.shape), 0.0), promotion


def inputs(series: int, promotion: np.ndarray, cut: int) -> GlobalInputs:
    ahead = AheadFeatures(("event_days_promotion",), np.zeros(series, dtype=np.int64), promotion[None, :, None])
    return GlobalInputs(np.zeros(series, dtype=np.int8), ahead, cut)


def run(history: Matrix, known: GlobalInputs) -> bt.Forecast:
    return lgbm(history, horizon=HORIZON, season_length=52, quantiles=QUANTILES, inputs=known)


def test_learns_across_series_what_the_calendar_says() -> None:
    values, promotion = demand()
    cut = values.shape[1] - HORIZON
    made = run(values[:, :cut], inputs(len(values), promotion, cut))
    actual = values[:, cut:]
    wape = np.abs(made.point - actual).sum() / actual.sum()
    naive = np.abs(values[:, cut - 52 : cut - 52 + HORIZON] - actual).sum() / actual.sum()
    assert wape < naive / 2
    promoted = promotion[cut:] > 0
    assert (made.point[:, promoted].mean() > 1.8 * made.point[:, ~promoted].mean()) and promoted.any()


def test_the_same_inputs_give_the_same_forecast() -> None:
    values, promotion = demand(series=80)
    cut = values.shape[1] - HORIZON
    one = run(values[:, :cut], inputs(80, promotion, cut))
    other = run(values[:, :cut].copy(), inputs(80, promotion, cut))
    np.testing.assert_array_equal(one.point, other.point)
    np.testing.assert_array_equal(one.quantiles, other.quantiles)


def test_quantiles_are_ordered_and_never_negative() -> None:
    values, promotion = demand(series=60)
    values[:30] = np.where(np.random.default_rng(3).random(values[:30].shape) < 0.7, 0.0, values[:30])
    cut = values.shape[1] - HORIZON
    made = run(values[:, :cut], inputs(60, promotion, cut))
    assert (made.quantiles >= 0).all() and (np.diff(made.quantiles, axis=2) >= 0).all()
    np.testing.assert_array_equal(made.point, made.quantiles[:, :, 1])


def test_a_series_starts_at_its_first_known_period_and_gaps_do_not_train() -> None:
    values, promotion = demand(series=4, periods=40)
    history = values[:, :40].copy()
    history[0, :10] = np.nan
    history[1, 20] = np.nan
    made = frames(history, inputs(4, promotion, 40), horizon=HORIZON, season_length=52)
    first = made.history.filter(made.history["unique_id"] == 0)
    assert first["ds"].min() == 10
    gap = (made.history["unique_id"] == 1).to_numpy() & (made.history["ds"] == 20).to_numpy()
    assert not made.train[gap].any()
    assert made.ahead is not None and made.ahead.height == 4 * HORIZON


def test_training_rows_are_capped() -> None:
    values, promotion = demand(series=50, periods=100)
    made = frames(values[:, :100], inputs(50, promotion, 100), horizon=HORIZON, season_length=52, max_rows=1000)
    assert made.train.sum() <= 1000


@pytest.mark.slow
def test_no_feature_reads_a_period_after_the_origin() -> None:
    values, promotion = demand(series=40, periods=120)
    series = pa.table({"item_code": [f"S{n:03d}" for n in range(40)]})
    periods = complete_periods("week", date(2026, 12, 7), 120)
    state = np.full(values[:, :120].shape, OBSERVED, dtype=np.int8)
    ahead = AheadFeatures(("event_days_promotion",), np.zeros(40, dtype=np.int64), promotion[None, :120, None])
    whole = Panel(series, "week", periods, values[:, :120], state).with_ahead(ahead)
    marked = whole.quantity.copy()
    marked[:, 100:] = 1e6  # after the origin
    settings = bt.BacktestSettings(horizon=HORIZON, step=HORIZON, decision_lag=(1, 4), origins=1)
    models = bt.with_benchmark({"lgbm": GlobalModel(lgbm)})
    cleansing = CleansingSettings(outliers=False)
    one = bt.forecast_origin(whole, 100, settings, models, cleansing)
    other = bt.forecast_origin(
        Panel(series, "week", periods, marked, state, None, ahead), 100, settings, models, cleansing
    )
    np.testing.assert_array_equal(one.point, other.point)
    np.testing.assert_array_equal(one.quantiles, other.quantiles)


def test_a_global_model_is_trained_once_on_every_part(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    def counted(history: Matrix, **how: object) -> bt.Forecast:
        calls.append(len(history))
        return lgbm(history, **how)  # type: ignore[arg-type]

    monkeypatch.setattr("horizon.ml.panel.BLOCK_CELLS", 400)  # parts of a few series
    values, promotion = demand(series=30, periods=60)
    series = pa.table({"item_code": [f"S{n:03d}" for n in range(30)]})
    periods = complete_periods("week", date(2026, 12, 7), 60)
    state = np.where(np.isfinite(values[:, :60]), OBSERVED, MISSING).astype(np.int8)
    whole = Panel(series, "week", periods, values[:, :60], state)
    settings = bt.BacktestSettings(horizon=4, step=4, decision_lag=(1, 2), origins=1)
    made = bt.forecast_origin(whole, 50, settings, bt.with_benchmark({"g": GlobalModel(counted)}), CleansingSettings())
    assert calls == [30]
    assert made.models == ("seasonal_naive", "g") and made.point.shape == (2, 30, 4)


@pytest.mark.parametrize(("available", "threads"), [(1, 1), (2, 2), (12, 4)])
def test_training_uses_no_more_threads_than_the_processors(
    monkeypatch: pytest.MonkeyPatch, available: int, threads: int
) -> None:
    asked: list[int] = []
    regressor = global_model._regressor

    def recorded(quantile: float, count: int) -> object:
        asked.append(count)
        return regressor(quantile, count)

    monkeypatch.setattr(cpus, "available_cpus", lambda: available)
    monkeypatch.setattr(global_model, "_regressor", recorded)
    values, promotion = demand(series=5, periods=60)
    run(values[:, :60], inputs(5, promotion, 60))
    assert asked == [threads] * len(QUANTILES)


def test_trainings_at_once_share_the_processors(monkeypatch: pytest.MonkeyPatch) -> None:
    in_use, most = 0, 0
    reserved = cpus.reserved

    @contextmanager
    def watched(threads: int) -> Iterator[int]:
        nonlocal in_use, most
        with reserved(threads) as given:
            in_use += given
            most = max(most, in_use)
            yield given
            in_use -= given

    monkeypatch.setattr(cpus, "available_cpus", lambda: 2)
    monkeypatch.setattr(global_model, "reserved", watched)
    values, promotion = demand(series=20, periods=60)
    known = inputs(20, promotion, 60)
    alone = run(values[:, :60], known)
    with ThreadPoolExecutor(3) as pool:
        made = list(pool.map(lambda _: run(values[:, :60], known), range(3)))
    assert most == 2
    for one in made:
        np.testing.assert_array_equal(one.quantiles, alone.quantiles)


# In a process of its own: the suite may limit OpenMP to one thread (tests/conftest.py), and it reads that only once.
COUNTS = """
import hashlib
import numpy as np
from horizon.ml import cpus
from horizon.ml.backtest import GlobalInputs
from horizon.ml.global_model import lgbm
rng = np.random.default_rng(7)
values = rng.poisson(rng.lognormal(2, 1.2, (80, 1)), (80, 100)) * (rng.random((80, 100)) < 0.6) * 1.0
known = GlobalInputs(np.zeros(80, dtype=np.int8), None, 100)
for count in (1, 2, 3, 4):
    cpus.available_cpus = lambda count=count: count
    made = lgbm(values, horizon=4, season_length=52, quantiles=(0.1, 0.5, 0.9), inputs=known)
    print(hashlib.sha256(made.quantiles.tobytes()).hexdigest())
"""


@pytest.mark.slow
def test_the_number_of_threads_changes_no_forecast() -> None:
    environment = {name: value for name, value in os.environ.items() if not name.startswith("OMP_")}
    environment["OMP_WAIT_POLICY"] = "passive"  # more threads than processors here: they must not spin
    done = subprocess.run(  # noqa: S603 - argv is the test interpreter and the script above
        [sys.executable, "-c", COUNTS], env=environment, capture_output=True, text=True, check=False, timeout=120
    )
    assert done.returncode == 0, done.stderr
    made = done.stdout.split()
    assert len(made) == 4 and len(set(made)) == 1
