"""Rolling origins, the frozen choice and the holdout (04-forecasting-engine §6)."""

from __future__ import annotations

import pickle
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import fields, replace
from datetime import date

import numpy as np
import pyarrow as pa
import pytest

from horizon.ml import backtest as bt
from horizon.ml.baselines import Forecast, seasonal_naive
from horizon.ml.classification import CLASSES, SHORT_HISTORY
from horizon.ml.cleansing import CleansingSettings
from horizon.ml.metrics import Matrix
from horizon.ml.panel import CENSORED, MISSING, OBSERVED, Panel, complete_periods
from horizon.ml.stockouts import IN_STOCK, NO_BALANCE, OUT_OF_STOCK, mark_stockouts, not_sold

SETTINGS = bt.BacktestSettings(horizon=4, step=3, decision_lag=(2, 3), origins=3)
CLEANSING = CleansingSettings()


def panel(quantity: Matrix, state: np.ndarray | None = None) -> Panel:
    states = np.where(np.isfinite(quantity), OBSERVED, MISSING) if state is None else state
    series = pa.table({"item_code": [f"S{n:03d}" for n in range(len(quantity))]})
    periods = complete_periods("week", date(2026, 12, 7), quantity.shape[1])
    return Panel(series, "week", periods, quantity, states.astype(np.int8))


def random_panel(seed: int = 0, series: int = 60, periods: int = 90) -> Panel:
    rng = np.random.default_rng(seed)
    values = rng.gamma(rng.choice([0.5, 20.0], (series, 1)), 10.0, (series, periods))
    values = np.where(rng.random(values.shape) < rng.choice([0.3, 1.0], (series, 1)), values, 0.0)
    values = np.where(rng.random(values.shape) < 0.02, values * 20, values)
    state = rng.choice([MISSING, OBSERVED, CENSORED], values.shape, p=[0.05, 0.9, 0.05])
    state[np.arange(periods) < rng.integers(0, periods, (series, 1))] = MISSING
    return panel(np.where(state == MISSING, np.nan, values), state)


def flat(history: Matrix, *, horizon: int, season_length: int, quantiles: Sequence[float]) -> Forecast:
    """A challenger: the mean of what is known."""
    point = np.repeat(np.nanmean(history, axis=1)[:, None], horizon, axis=1)
    return Forecast(point, np.repeat(point[:, :, None], len(quantiles), axis=2))


MODELS = bt.with_benchmark({"flat": flat})


def forecast(whole: Panel, cut: int, settings: bt.BacktestSettings = SETTINGS, **how: object) -> bt.Origin:
    return bt.forecast_origin(whole, cut, settings, MODELS, CLEANSING, **how)  # type: ignore[arg-type]


def assert_same(one: object, other: object) -> None:
    for item in fields(one):  # type: ignore[arg-type]
        a, b = getattr(one, item.name), getattr(other, item.name)
        np.testing.assert_array_equal(a, b, err_msg=item.name)


# ---- windows ----------------------------------------------------------------------------------------------- #


def test_no_rolling_window_reaches_the_holdout() -> None:
    assert SETTINGS.rolling_cuts(40) == (26, 29, 32)  # the last forecasts 33 to 36; the holdout is 37 to 40
    assert SETTINGS.rolling_cuts(15) == (1, 4, 7)
    with pytest.raises(ValueError, match="more than 14 periods, got 14"):
        SETTINGS.rolling_cuts(14)


@pytest.mark.parametrize(
    "change",
    [
        {"horizon": 0},
        {"step": 0},
        {"origins": 0},
        {"decision_lag": (0, 2)},
        {"decision_lag": (3, 2)},
        {"lag_ranges": ((1, 5),)},
        {"quantiles": ()},
        {"quantiles": (0.5, 0.1)},
        {"quantiles": (0.0, 0.5)},
    ],
)
def test_settings_that_make_no_sense_are_refused(change: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="positive|horizon|quantiles"):
        replace(SETTINGS, **change)  # type: ignore[arg-type]


def test_an_origin_needs_history_and_outcomes() -> None:
    for cut in (0, 87):
        with pytest.raises(ValueError, match="origin after"):
            forecast(random_panel(), cut)


# ---- nothing sees what comes later -------------------------------------------------------------------------- #


def choose_lowest(errors: bt.RollingErrors) -> np.ndarray:
    return np.argmin(errors.absolute_error, axis=1)


def rolling(whole: Panel) -> tuple[list[bt.Origin], bt.RollingErrors]:
    known = bt.before_holdout(whole, SETTINGS)
    origins = [forecast(known, cut) for cut in SETTINGS.rolling_cuts(len(whole.periods))]
    scopes = bt.scopes_of(mark_stockouts(known, CLEANSING)[0], np.nansum(known.quantity, axis=1))
    return origins, bt.rolling_errors(known, origins, scopes, SETTINGS)


def test_the_holdout_changes_nothing_before_it() -> None:
    whole = random_panel()
    other = panel(whole.quantity.copy(), whole.state.copy())
    other.quantity[:, -4:] = np.random.default_rng(9).gamma(1.0, 1e4, (60, 4))
    other.state[:, -4:] = OBSERVED
    stock = np.random.default_rng(1).choice([NO_BALANCE, IN_STOCK, OUT_OF_STOCK], whole.state.shape).astype(np.int8)
    other_stock = stock.copy()
    other_stock[:, -4:] = OUT_OF_STOCK
    whole, other = whole.with_stock(stock), other.with_stock(other_stock)

    (origins, errors), (origins_other, errors_other) = rolling(whole), rolling(other)

    for one, two in zip(origins, origins_other, strict=True):
        assert_same(one, two)
    np.testing.assert_array_equal(errors.scopes.demand_class, errors_other.scopes.demand_class)
    np.testing.assert_array_equal(choose_lowest(errors), choose_lowest(errors_other))
    assert len(set(choose_lowest(errors).tolist())) == 2  # the choice does depend on the rolling origins


def test_an_origin_that_reaches_the_holdout_cannot_choose() -> None:
    whole = random_panel()
    origins, errors = rolling(whole)
    known = bt.before_holdout(whole, SETTINGS)
    for cut in (83, 86):  # one period into the holdout, and all of it
        with pytest.raises(ValueError, match="reaches the holdout"):
            bt.rolling_errors(known, [*origins, forecast(whole, cut)], errors.scopes, SETTINGS)
    with pytest.raises(ValueError, match="origin after"):
        forecast(known, 83)


def test_an_origin_is_classified_and_cleansed_with_its_own_history_only() -> None:
    whole = random_panel(3)
    later = panel(whole.quantity.copy(), whole.state.copy())
    later.quantity[:, 60:] *= 50
    later.state[:, 70:] = CENSORED
    one, two = forecast(whole, 60), forecast(later, 60)
    np.testing.assert_array_equal(one.point, two.point)
    np.testing.assert_array_equal(one.quantiles, two.quantiles)
    np.testing.assert_array_equal(one.scale, two.scale)


def test_models_learn_from_the_cleansed_target_and_are_scored_on_the_recorded_demand() -> None:
    values = np.full((1, 40), 10.0)
    values[0, 35], values[0, 38] = 500.0, 500.0  # one outlier before the origin, one after it
    origin = forecast(panel(values), 36)
    assert origin.point[0].max() < 25 and origin.recorded.tolist() == [[10.0, 10.0, 500.0, 10.0]]


# ---- stockouts found from inventory (#266) ------------------------------------------------------------------- #


def with_empty_shelves(*empty: int) -> tuple[Panel, np.ndarray]:
    """Two steady items; the first sells nothing in the `empty` periods, and its balances say that it had no stock."""
    values = np.tile(10.0 + np.arange(80) % 2, (2, 1))
    values[0, list(empty)] = 0.0
    stock = np.full(values.shape, IN_STOCK, dtype=np.int8)
    stock[0, list(empty)] = OUT_OF_STOCK
    return panel(values), stock


def test_an_origin_finds_stockouts_with_the_balances_before_it_only() -> None:
    demand, stock = with_empty_shelves(*range(52, 56), 60, 61)
    one = forecast(demand.with_stock(stock), 60)
    assert one.point[1, 0].min() > 10  # the mean of a target without the zeros
    assert forecast(demand, 60).point[1, 0].max() < 10

    later, later_stock = panel(demand.quantity.copy()), stock.copy()
    later.quantity[:, 60:] = 500.0
    later_stock[:, 60:] = OUT_OF_STOCK
    for balances in (later_stock, np.where(np.arange(80) < 60, stock, NO_BALANCE).astype(np.int8)):
        two = forecast(later.with_stock(balances), 60)
        np.testing.assert_array_equal(one.point, two.point)
        np.testing.assert_array_equal(one.quantiles, two.quantiles)
        np.testing.assert_array_equal(one.scale, two.scale)


def test_later_demand_does_not_decide_what_an_origin_finds() -> None:
    values = np.where(np.arange(80) % 2, 11.0, 10.0)[None]
    values[0, 53:57] = np.nan  # with few periods known before it, the level of period 59 leans on the later ones
    values[0, 59] = 8.0
    later = values.copy()
    later[0, 60:] = 1.0  # over all of its periods, the 8 of period 59 is not below the expected demand
    stock = np.full(values.shape, IN_STOCK, dtype=np.int8)
    stock[0, 59] = OUT_OF_STOCK
    one, two = panel(values).with_stock(stock), panel(later).with_stock(stock)
    assert [mark_stockouts(whole, CLEANSING)[2].any() for whole in (one, two)] == [True, False]

    before, after = forecast(one, 60), forecast(two, 60)
    np.testing.assert_array_equal(before.point, after.point)
    np.testing.assert_array_equal(before.quantiles, after.quantiles)
    np.testing.assert_array_equal(before.scale, after.scale)


def test_a_found_stockout_is_treated_as_one_the_tenant_marked() -> None:
    empty = (*range(52, 56), 61)  # before the origin, and one of the periods it forecasts
    demand, stock = with_empty_shelves(*empty)
    state = demand.state.copy()
    state[0, list(empty)] = CENSORED
    seen: list[tuple[Matrix, bt.GlobalInputs]] = []

    def recorder(history: Matrix, *, inputs: bt.GlobalInputs, **how: object) -> Forecast:
        seen.append((history, inputs))
        return flat(history, **how)  # type: ignore[arg-type]

    models = {**MODELS, "trained": bt.GlobalModel(recorder)}
    found, marked = (
        bt.forecast_origin(whole, 60, SETTINGS, models, CLEANSING)
        for whole in (demand.with_stock(stock), panel(demand.quantity, state))
    )

    assert_same(found, marked)
    assert found.scored.tolist() == [[True, False, True, True], [True] * 4]
    (target, inputs), (target_marked, inputs_marked) = seen
    np.testing.assert_array_equal(target, target_marked)
    np.testing.assert_array_equal(inputs.demand_class, inputs_marked.demand_class)
    assert target[0, 52:56].min() > 10  # the expected demand, not the zeros that were recorded


def test_an_origin_inside_a_long_stockout_finds_what_came_before_it() -> None:
    demand, stock = with_empty_shelves(*range(50, 65))
    origin = forecast(demand.with_stock(stock), 60)
    assert origin.point[1, 0].min() > 10  # the mean of a target without the zeros of periods 50 to 59
    assert not origin.scored[0].any() and origin.scored[1].all()


def test_an_origin_between_two_empty_balances_does_not_use_the_later_one() -> None:
    demand, stock = with_empty_shelves(*range(56, 65))
    stock[0, 57:64] = NO_BALANCE  # empty balances in periods 56 and 64 only, and the origin is at 60
    without = stock.copy()
    without[0, 64] = NO_BALANCE
    one, two = forecast(demand.with_stock(stock), 60), forecast(demand.with_stock(without), 60)
    np.testing.assert_array_equal(one.point, two.point)
    np.testing.assert_array_equal(one.quantiles, two.quantiles)
    np.testing.assert_array_equal(one.scale, two.scale)
    assert not one.scored[0].any() and two.scored[0].all()  # it only says what is not scored


def test_the_periods_after_the_end_of_sales_are_scored_and_learnt_as_recorded() -> None:
    demand, stock = with_empty_shelves(*range(50, 80))
    items = pa.table({"item_code": ["S000"], "last_day_sold": pa.nulls(1, pa.date32())})
    known = demand.with_stock(stock)
    origin = forecast(known.with_not_sold(not_sold(known, items)), 60)
    assert_same(origin, forecast(demand, 60))
    assert origin.scored.all() and not forecast(known, 60).scored[0].any()


def test_the_periods_before_a_launch_are_scored_and_learnt_as_recorded() -> None:
    demand, stock = with_empty_shelves(*range(65))
    ended = pa.table({"item_code": pa.array([], pa.string()), "last_day_sold": pa.array([], pa.date32())})
    launch = pa.array([demand.periods[65].item()], pa.date32())
    known = demand.with_stock(stock)
    dated = known.with_not_sold(not_sold(known, ended, pa.table({"item_code": ["S000"], "launch_date": launch})))
    assert_same(forecast(dated, 70), forecast(demand, 70))
    assert not np.array_equal(forecast(known, 70).point, forecast(demand, 70).point)
    assert forecast(dated, 60).scored.all()


def test_the_stock_of_a_scored_period_reaches_no_model() -> None:
    demand, stock = with_empty_shelves(61)
    one, two = forecast(demand, 60), forecast(demand.with_stock(stock), 60)
    np.testing.assert_array_equal(one.point, two.point)
    np.testing.assert_array_equal(one.scale, two.scale)
    assert one.scored.all() and np.argwhere(~two.scored).tolist() == [[0, 1]]


def test_found_stockouts_are_the_same_in_parts(monkeypatch: pytest.MonkeyPatch) -> None:
    whole = random_panel(6)
    stock = np.random.default_rng(2).choice([NO_BALANCE, IN_STOCK, OUT_OF_STOCK], whole.state.shape).astype(np.int8)
    together = forecast(whole.with_stock(stock), 70)
    assert (together.scored != forecast(whole, 70).scored).any()
    monkeypatch.setattr("horizon.ml.panel.BLOCK_CELLS", 7 * 90)
    assert_same(forecast(whole.with_stock(stock), 70), together)


def test_stock_of_another_shape_is_refused() -> None:
    with pytest.raises(ValueError, match="shape"):
        random_panel().with_stock(np.zeros((1, 1), dtype=np.int8))


# ---- scores ------------------------------------------------------------------------------------------------- #


def scores(
    point: Matrix, recorded: Matrix, scored: np.ndarray | None = None, scale: Sequence[float] = (1.0,)
) -> dict[tuple[str, tuple[int, int]], bt.Score]:
    count, lags = recorded.shape
    origin = bt.Origin(
        10,
        (bt.BENCHMARK,),
        np.arange(count),
        point[None],
        np.zeros((1, count, lags, 3)),
        recorded,
        np.isfinite(recorded) if scored is None else scored,
        np.broadcast_to(np.asarray(scale), (count,)),
    )
    scopes = bt.Scopes(np.arange(count, dtype=np.int8) % 2 * 2, bt.value_class_a(np.nansum(recorded, axis=1)))
    return {(s.scope, s.lags): s for s in bt.score_window("rolling", [origin], scopes, SETTINGS)}


def test_scores_worked_by_hand() -> None:
    recorded = np.array([[10.0, 10, 10, 10], [0, 4, 0, 0]])
    point = np.array([[12.0, 8, 10, 20], [1, 1, 1, 0]])
    found = scores(point, recorded, scale=(2.0, 0.5))

    everything = found[bt.ALL, (1, 4)]
    assert (everything.series, everything.scored_periods, everything.demand) == (2, 8, 44.0)
    assert everything.absolute_error == 14 + 5
    assert everything.wape == pytest.approx(19 / 44) and everything.bias == pytest.approx(9 / 44)
    assert everything.mase == pytest.approx(((14 / 4) / 2 + (5 / 4) / 0.5) / 2)
    assert everything.share_above_zero == 7 / 8
    decision = found[bt.ALL, (2, 3)]  # lags 2 and 3 only
    assert decision.absolute_error == 2 + 4 and decision.wape == pytest.approx(6 / 24)
    assert found["smooth", (1, 4)].wape == pytest.approx(14 / 40)
    assert found["intermittent", (1, 4)].wape == pytest.approx(5 / 4)
    assert found[bt.VALUE_A, (1, 4)].absolute_error == 14


def test_the_quantiles_coverage_and_pinball_loss_worked_by_hand() -> None:
    recorded = np.array([[10.0, 10], [4, 0]])
    origin = bt.Origin(
        10,
        (bt.BENCHMARK,),
        np.arange(2),
        recorded[None],
        np.array([[[[8.0, 10, 12], [11, 12, 13]], [[1, 2, 3], [0, 0, 1]]]]),
        recorded,
        np.ones((2, 2), dtype=bool),
        np.ones(2),
    )
    scopes = bt.Scopes(np.zeros(2, dtype=np.int8), np.ones(2, dtype=bool))
    settings = bt.BacktestSettings(horizon=2, step=1, decision_lag=(1, 2), origins=1)
    found = {(s.scope, s.lags): s for s in bt.score_window("holdout", [origin], scopes, settings)}[bt.ALL, (1, 2)]
    assert found.coverage == 2 / 4  # 10 in [8, 12] and 0 in [0, 1]; 10 below 11 and 4 above 3
    # Pinball per period, summed over p10, p50, p90: 0.2 + 0 + 0.2; 0.9 + 1 + 0.3; 0.3 + 1 + 0.9; 0 + 0 + 0.1
    assert found.pinball == pytest.approx((0.4 + 2.2 + 2.2 + 0.1) / 24 / 3)


def test_a_window_without_quantiles_has_no_coverage() -> None:
    found = scores(np.ones((2, 4)), np.ones((2, 4)))
    assert found[bt.ALL, (1, 4)].coverage is not None  # its quantiles are zeros
    origin = bt.Origin(
        10,
        (bt.BENCHMARK,),
        np.arange(1),
        np.ones((1, 1, 4)),
        np.empty((1, 1, 4, 0)),
        np.ones((1, 4)),
        np.ones((1, 4), dtype=bool),
        np.ones(1),
    )
    scopes = bt.Scopes(np.zeros(1, dtype=np.int8), np.ones(1, dtype=bool))
    rolling = bt.score_window("rolling", [origin], scopes, SETTINGS)
    assert all(s.coverage is None and s.pinball is None for s in rolling)


def test_a_scope_without_demand_has_no_wape_but_says_what_was_forecast() -> None:
    score = scores(np.array([[0.0, 3, 0, 1]]), np.zeros((1, 4)), scale=(np.nan,))[bt.ALL, (1, 4)]
    assert score.wape is None and score.bias is None and score.mase is None
    assert score.absolute_error == 4.0 and score.share_above_zero == 0.5


def test_periods_without_a_known_demand_are_counted_and_not_scored() -> None:
    recorded = np.array([[10.0, np.nan, 2.0, 10.0]])
    score = scores(np.full((1, 4), 10.0), recorded, np.array([[True, False, False, True]]))[bt.ALL, (1, 4)]
    assert (score.scored_periods, score.unscored_periods, score.wape) == (2, 2, 0.0)
    nothing = scores(np.full((1, 4), 10.0), recorded, np.zeros((1, 4), dtype=bool))[bt.ALL, (1, 4)]
    assert (nothing.series, nothing.scored_periods, nothing.wape, nothing.share_above_zero) == (0, 0, None, None)


def test_a_breakout_is_the_score_of_its_series_alone() -> None:
    whole = random_panel(4, series=120)
    origins, errors = rolling(whole)
    found = {(s.model, s.scope, s.lags): s for s in bt.score_window("rolling", origins, errors.scopes, SETTINGS)}
    for scope, mask in errors.scopes.masks().items():
        assert mask.any(), scope
        alone = panel(whole.quantity[mask], whole.state[mask])
        theirs, their_errors = rolling(alone)
        only = bt.score_window("rolling", theirs, their_errors.scopes, SETTINGS)
        for score in (s for s in only if s.scope == bt.ALL):
            expected = found[score.model, scope, score.lags]
            for name in ("series", "scored_periods", "unscored_periods"):
                assert getattr(score, name) == getattr(expected, name)
            for name in ("demand", "absolute_error", "wape", "bias", "mase", "share_above_zero"):
                assert getattr(score, name) == pytest.approx(getattr(expected, name)), (scope, name)


def test_the_top_value_class_makes_most_of_the_value() -> None:
    assert bt.value_class_a(np.array([5.0, 70, 15, 10])).tolist() == [False, True, True, False]
    assert bt.value_class_a(np.array([1.0, 99])).tolist() == [False, True]
    assert bt.value_class_a(np.array([0.0, -5, np.nan])).tolist() == [False] * 3


def test_a_series_is_in_one_class_scope() -> None:
    codes = np.array([*range(len(CLASSES)), SHORT_HISTORY], dtype=np.int8)
    masks = bt.Scopes(codes, np.zeros(5, dtype=bool)).masks()
    assert sum(masks[name] for name in (*CLASSES, bt.UNCLASSIFIED)).tolist() == [1] * 5


# ---- the choice and the models ------------------------------------------------------------------------------ #


def test_the_choice_is_reported_on_the_holdout_for_each_series() -> None:
    whole = random_panel(5)
    _, errors = rolling(whole)
    choice = bt.check_choice(choose_lowest(errors), errors)
    holdout = forecast(whole, 86)
    found = {(s.model, s.scope, s.lags): s for s in bt.score_window("h", [holdout], errors.scopes, SETTINGS, choice)}
    picked = holdout.point[choice[holdout.series], np.arange(len(holdout.series))]
    expected = np.abs(np.where(holdout.scored, picked - holdout.recorded, 0.0)).sum()
    assert found[bt.CHOSEN, bt.ALL, (1, 4)].absolute_error == pytest.approx(expected)
    assert {model for model, _, _ in found} == {"seasonal_naive", "flat", "chosen"}


def test_a_choice_that_is_not_a_model_is_refused() -> None:
    _, errors = rolling(random_panel())
    for wrong in (np.zeros(3, dtype=np.int64), np.full(60, 2), np.full(60, -1)):
        with pytest.raises(ValueError, match="choice"):
            bt.check_choice(wrong, errors)
    np.testing.assert_array_equal(bt.choose_benchmark(errors), np.zeros(60))


def test_seasonal_naive_is_always_computed_and_is_never_replaced() -> None:
    assert bt.with_benchmark({}) == {"seasonal_naive": seasonal_naive}
    assert bt.with_benchmark({"flat": flat, "seasonal_naive": flat}) == {"seasonal_naive": seasonal_naive, "flat": flat}
    for name in ("chosen", "", "Mean", "a/b", "../other", "a=b"):
        with pytest.raises(ValueError, match="not a name for a model"):
            bt.with_benchmark({name: flat})


def test_a_forecast_that_breaks_the_contract_names_its_model() -> None:
    def unknown(history: Matrix, *, horizon: int, season_length: int, quantiles: Sequence[float]) -> Forecast:
        made = flat(history, horizon=horizon, season_length=season_length, quantiles=quantiles)
        return Forecast(made.point * np.nan, made.quantiles)

    def short(history: Matrix, *, horizon: int, season_length: int, quantiles: Sequence[float]) -> Forecast:
        return flat(history, horizon=horizon - 1, season_length=season_length, quantiles=quantiles)

    def negative(history: Matrix, *, horizon: int, season_length: int, quantiles: Sequence[float]) -> Forecast:
        made = flat(history, horizon=horizon, season_length=season_length, quantiles=quantiles)
        return Forecast(made.point - 1e6, made.quantiles)

    def crossed(history: Matrix, *, horizon: int, season_length: int, quantiles: Sequence[float]) -> Forecast:
        made = flat(history, horizon=horizon, season_length=season_length, quantiles=quantiles)
        return Forecast(made.point, made.quantiles + np.array([2.0, 1.0, 3.0]))

    for model, message in (
        (unknown, "bad gave a forecast that is not a number"),
        (short, "bad gave .* wrong shape"),
        (negative, "bad gave a negative forecast"),
        (crossed, "bad gave .* quantiles that decrease"),
    ):
        with pytest.raises(ValueError, match=message):
            bt.forecast_origin(random_panel(), 60, SETTINGS, {"bad": model}, CLEANSING)


def test_parts_and_other_runners_give_the_same_result(monkeypatch: pytest.MonkeyPatch) -> None:
    whole = random_panel(6)
    together = forecast(whole, 70)

    def elsewhere(function: Callable[[Panel], bt.Origin], parts: Iterable[Panel], /) -> list[bt.Origin]:
        """What a cluster does: the function, its parts and its results travel."""
        sent = [pickle.dumps((function, part)) for part in parts]
        assert len(sent) == 9
        results = []
        for message in sent:
            remote, part = pickle.loads(message)  # noqa: S301 - made above
            results.append(pickle.loads(pickle.dumps(remote(part))))  # noqa: S301
        return results

    monkeypatch.setattr("horizon.ml.panel.BLOCK_CELLS", 7 * 90)
    assert_same(forecast(whole, 70, runner=elsewhere), together)
    with ThreadPoolExecutor(4) as pool:
        assert_same(forecast(whole, 70, runner=pool.map), together)


def test_a_series_is_forecast_from_its_first_known_period_on() -> None:
    values = np.full((3, 40), 5.0)
    values[1, :36], values[2, :35] = np.nan, np.nan
    origin = forecast(panel(values), 36)
    assert origin.series.tolist() == [0, 2]
    nothing = forecast(panel(values[1:2]), 36)
    assert nothing.point.shape == (2, 0, 4)
    empty = bt.score_window("rolling", [nothing], bt.Scopes(np.array([0], np.int8), np.array([False])), SETTINGS)
    assert {score.scored_periods for score in empty} == {0}


def test_a_history_without_series_has_no_forecasts_and_no_scores() -> None:
    origins, errors = rolling(panel(np.empty((0, 40))))
    assert bt.check_choice(bt.choose_benchmark(errors), errors).shape == (0,)
    assert {s.series for s in bt.score_window("rolling", origins, errors.scopes, SETTINGS)} == {0}


# ---- choosing a model per series ------------------------------------------------------------------------------ #


def errors_of(absolute: list[list[float]], scored: list[int]) -> bt.RollingErrors:
    count = len(absolute)
    scopes = bt.Scopes(np.zeros(count, dtype=np.int8), np.zeros(count, dtype=bool))
    return bt.RollingErrors(
        ("seasonal_naive", "ets", "tsb"),
        np.array(absolute, dtype=np.float64),
        np.ones(count),
        np.array(scored, dtype=np.int64),
        scopes,
    )


def test_lowest_error_picks_each_series_model() -> None:
    errors = errors_of([[5.0, 3.0, 4.0], [5.0, 6.0, 1.0], [2.0, 3.0, 4.0]], [4, 4, 4])
    assert bt.choose_lowest_error(errors).tolist() == [1, 2, 0]


def test_ties_and_unscored_series_keep_the_benchmark() -> None:
    errors = errors_of([[3.0, 3.0, 3.0], [9.0, 1.0, 2.0], [4.0, np.nan, 1.0]], [4, 0, 4])
    # A tie keeps seasonal naive; a series never scored has nothing to choose by; NaN is never the lowest.
    assert bt.choose_lowest_error(errors).tolist() == [0, 0, 2]


def test_the_choice_rule_has_its_own_name_in_a_run() -> None:
    from horizon.modules.forecasting.application.backtesting import rule_name

    assert rule_name(bt.choose_lowest_error) != rule_name(bt.choose_benchmark)


@pytest.mark.slow
def test_the_challengers_compete_and_the_holdout_does_not_choose() -> None:
    from horizon.ml.challengers import CHALLENGERS

    models = bt.with_benchmark(CHALLENGERS)
    whole = random_panel(3, series=30)
    other = panel(whole.quantity.copy(), whole.state.copy())
    other.quantity[:, -4:] = np.random.default_rng(9).gamma(1.0, 1e4, (30, 4))
    other.state[:, -4:] = OBSERVED

    def choice(of: Panel) -> np.ndarray:
        known = bt.before_holdout(of, SETTINGS)
        origins = [
            bt.forecast_origin(known, cut, SETTINGS, models, CLEANSING)
            for cut in SETTINGS.rolling_cuts(len(of.periods))
        ]
        scopes = bt.scopes_of(known, np.nansum(known.quantity, axis=1))
        errors = bt.rolling_errors(known, origins, scopes, SETTINGS)
        return bt.check_choice(bt.choose_lowest_error(errors), errors)

    chosen = choice(whole)
    np.testing.assert_array_equal(chosen, choice(other))
    assert len(set(chosen.tolist())) >= 2  # more than one model wins somewhere


def test_the_intermittent_models_are_chosen_where_their_error_is_lowest() -> None:
    from horizon.ml.challengers import CHALLENGERS

    rng = np.random.default_rng(4)
    quantity = np.where(rng.random((40, 90)) < 0.25, rng.poisson(6, (40, 90)), 0).astype(float)
    sparse = panel(quantity, np.full(quantity.shape, OBSERVED, dtype=np.int8))
    # Among the models for intermittent demand and ETS: against every challenger, which one is strictly the lowest
    # on 40 random series is chance.
    models = bt.with_benchmark({name: CHALLENGERS[name] for name in ("ets", "tsb", "croston", "sba", "adida")})
    known = bt.before_holdout(sparse, SETTINGS)
    origins = [bt.forecast_origin(known, cut, SETTINGS, models, CLEANSING) for cut in SETTINGS.rolling_cuts(90)]
    errors = bt.rolling_errors(known, origins, bt.scopes_of(known, np.nansum(known.quantity, axis=1)), SETTINGS)
    chosen = bt.check_choice(bt.choose_lowest_error(errors), errors)
    names = list(models)
    for name in ("croston", "sba", "adida"):
        column = errors.absolute_error[:, names.index(name)]
        others = np.delete(errors.absolute_error, names.index(name), axis=1)
        lowest = np.flatnonzero(column < others.min(axis=1))  # strictly lowest error: no tie
        assert lowest.size, f"{name} is never the lowest on intermittent demand"
        assert (chosen[lowest] == names.index(name)).all()
