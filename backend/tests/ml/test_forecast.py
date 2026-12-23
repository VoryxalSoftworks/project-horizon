"""The forecast of a run: each series by its chosen model, after the whole history (issue #101)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date

import numpy as np
import pytest
from test_backtest import CLEANSING, MODELS, assert_same, flat, panel, random_panel, with_empty_shelves

from horizon.ml import forecast as fc
from horizon.ml.backtest import GlobalInputs, GlobalModel
from horizon.ml.baselines import Forecast, seasonal_naive
from horizon.ml.classification import classify
from horizon.ml.cleansing import cleanse, training_target
from horizon.ml.panel import CENSORED, Panel, periods_after
from horizon.ml.selection import one_model

QUANTILES = (0.1, 0.5, 0.9)


def future(whole: Panel, choice: np.ndarray, **how: object) -> fc.Future:
    return fc.forecast_future(
        whole,
        one_model(choice, len(MODELS)),
        MODELS,
        horizon=4,
        quantiles=QUANTILES,
        cleansing=CLEANSING,
        **how,  # type: ignore[arg-type]
    )


def test_each_series_is_forecast_by_its_chosen_model() -> None:
    whole = random_panel(series=40, periods=60)
    choice = np.arange(40) % 2  # 0 is seasonal naive, 1 the mean
    made = future(whole, choice)

    known = made.series
    target = training_target(whole, cleanse(whole, classify(whole), CLEANSING))
    for number, model in enumerate((seasonal_naive, flat)):
        rows = choice[known] == number
        alone = model(target[known[rows]], horizon=4, season_length=52, quantiles=QUANTILES)
        np.testing.assert_allclose(made.point[rows], alone.point)
        np.testing.assert_allclose(made.quantiles[rows], alone.quantiles)


def test_a_series_gets_the_weighted_average_of_its_models() -> None:
    whole = random_panel(series=40, periods=60)
    seen: list[int] = []

    def trained(history: np.ndarray, *, inputs: GlobalInputs, **how: object) -> Forecast:
        return flat(2 * history, **how)  # type: ignore[arg-type]

    def counted(history: np.ndarray, **how: object) -> Forecast:
        seen.append(len(history))
        return flat(history, **how)  # type: ignore[arg-type]

    models = {"seasonal_naive": seasonal_naive, "mean": counted, "trained": GlobalModel(trained)}
    weights = np.tile([0.5, 0.2, 0.3], (40, 1))
    weights[10:] = [0.4, 0.0, 0.6]

    def made(used: np.ndarray) -> fc.Future:
        return fc.forecast_future(whole, used, models, horizon=4, quantiles=QUANTILES, cleansing=CLEANSING)

    alone = [made(one_model(np.full(40, number), 3)) for number in range(3)]
    seen.clear()
    average = made(weights)
    assert seen == [int((average.series < 10).sum())]  # each model once, and only for the series that use it
    for name in ("point", "quantiles"):
        share = weights[average.series].T.reshape(3, -1, *[1] * (getattr(average, name).ndim - 1))
        expected = (share * np.stack([getattr(one, name) for one in alone])).sum(axis=0)
        np.testing.assert_allclose(getattr(average, name), expected)


def test_the_periods_follow_the_history() -> None:
    whole = panel(np.ones((2, 10)))
    made = future(whole, np.zeros(2, dtype=np.int64))

    assert made.periods[0] == whole.periods[-1] + np.timedelta64(7, "D")
    assert len(made.periods) == 4 and (np.diff(made.periods) == np.timedelta64(7, "D")).all()


def test_a_series_without_a_known_period_has_no_forecast() -> None:
    quantity = np.ones((3, 10))
    quantity[1] = np.nan
    made = future(panel(quantity), np.zeros(3, dtype=np.int64))

    np.testing.assert_array_equal(made.series, [0, 2])


def test_the_runner_does_not_change_the_forecast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("horizon.ml.panel.BLOCK_CELLS", 300)  # several blocks
    whole = random_panel(series=50, periods=60)
    choice = (np.arange(50) * 7) % 2

    with ThreadPoolExecutor(4) as pool:
        assert_same(future(whole, choice), future(whole, choice, runner=pool.map))


def test_a_found_stockout_is_trained_on_as_one_the_tenant_marked() -> None:
    demand, stock = with_empty_shelves(*range(60, 80))
    state = demand.state.copy()
    state[0, 60:] = CENSORED
    seen: list[np.ndarray] = []

    def recorder(history: np.ndarray, *, inputs: GlobalInputs, **how: object) -> Forecast:
        seen.append(history)
        return flat(history, **how)  # type: ignore[arg-type]

    models = {**MODELS, "trained": GlobalModel(recorder)}
    for number in (1, 2):  # the mean, alone and as a global model
        used = one_model(np.full(2, number), 3)
        recorded, found, marked = (
            fc.forecast_future(whole, used, models, horizon=4, quantiles=QUANTILES, cleansing=CLEANSING)
            for whole in (demand, demand.with_stock(stock), panel(demand.quantity, state))
        )
        assert_same(found, marked)
        assert found.point[0].min() > 10 > recorded.point[0].max()
    np.testing.assert_array_equal(seen[1], seen[2])

    ended = demand.with_stock(stock).with_not_sold(np.array([[False] * 60 + [True] * 20, [False] * 80]))
    assert_same(future(ended, np.ones(2, dtype=np.int64)), future(demand, np.ones(2, dtype=np.int64)))


@pytest.mark.parametrize("weights", [[[1.0, 0.0]], [[0.0, 0.0], [1.0, 0.0]], [[2.0, -1.0], [1.0, 0.0]], [[1.0], [1.0]]])
def test_weights_that_do_not_fit_the_series_and_models_are_refused(weights: list[list[float]]) -> None:
    with pytest.raises(ValueError, match="weight"):
        fc.forecast_future(
            panel(np.ones((2, 10))), np.array(weights), MODELS, horizon=4, quantiles=QUANTILES, cleansing=CLEANSING
        )


@pytest.mark.parametrize(
    ("bucket", "last", "expected"),
    [
        ("day", date(2026, 12, 31), [date(2027, 1, 1), date(2027, 1, 2)]),
        ("week", date(2026, 12, 28), [date(2027, 1, 4), date(2027, 1, 11)]),
        ("month", date(2026, 12, 1), [date(2027, 1, 1), date(2027, 2, 1)]),
    ],
)
def test_periods_after_counts_from_the_last_period(bucket: str, last: date, expected: list[date]) -> None:
    got = periods_after(bucket, np.datetime64(last, "D"), 2)  # type: ignore[arg-type]
    assert [day.astype(date) for day in got] == expected
