"""The models averaged for each series: the best three of the rolling origins, by inverse error (issue #28)."""

from __future__ import annotations

import numpy as np
import pyarrow as pa
import pytest
from test_backtest import CLEANSING, SETTINGS, random_panel

from horizon.ml import backtest as bt
from horizon.ml import calibration
from horizon.ml import selection as sel
from horizon.ml.backtest import RollingErrors, Scopes
from horizon.ml.challengers import croston, mean, naive, sba, window_mean
from horizon.ml.classification import LUMPY, SMOOTH

NAMES = ("seasonal_naive", "a", "b", "c", "d")
ZOO = bt.with_benchmark({"mean": mean, "naive": naive, "croston": croston, "sba": sba, "window_mean": window_mean})


def errors_of(
    rows: list[list[float]],
    *,
    scored: list[int] | None = None,
    possible: int = 10,
    demand_class: list[int] | None = None,
    value_a: list[bool] | None = None,
    unit_value: list[float] | None = None,
) -> RollingErrors:
    count = len(rows)
    scopes = Scopes(
        np.array(demand_class or [SMOOTH] * count, dtype=np.int8),
        np.array(value_a or [False] * count),
        None if unit_value is None else np.array(unit_value),
    )
    known = np.array(scored if scored is not None else [possible] * count)
    return RollingErrors(NAMES, np.array(rows, dtype=np.float64), np.ones(count), known, scopes, possible)


def test_the_best_three_are_weighted_by_inverse_error() -> None:
    weights = sel.choose_top_k(errors_of([[10, 4, 3, 2, 5]]))
    # a, b and c: 1/4, 1/3 and 1/2, over 13/12
    np.testing.assert_allclose(weights, [[0, 3 / 13, 4 / 13, 6 / 13, 0]])


def test_a_model_with_more_than_twice_the_error_of_the_best_is_left_out() -> None:
    weights = sel.choose_top_k(errors_of([[10, 1, 2, 2.001, 9], [10, 1, 4, 4.3, 4.5], [9, 0, 1e-9, 5, 0]]))
    np.testing.assert_allclose(weights[0], [0, 2 / 3, 1 / 3, 0, 0])  # exactly twice stays
    np.testing.assert_array_equal(weights[1], [0, 1, 0, 0, 0])
    np.testing.assert_array_equal(weights[2], [0, 0.5, 0, 0, 0.5])  # twice nothing is nothing


def test_a_model_worse_than_seasonal_naive_is_never_a_member() -> None:
    weights = sel.choose_top_k(errors_of([[3, 9, 1, 8, np.nan], [2, 3, 3, 3, 3], [2, 2, 2, 3, 3], [0, 0, 1, 1, 1]]))
    np.testing.assert_array_equal(weights[0], [0, 0, 1, 0, 0])
    for row in weights[1:]:  # nothing beats it, also on a tie
        np.testing.assert_array_equal(row, [1, 0, 0, 0, 0])


def test_a_model_without_error_takes_the_whole_weight() -> None:
    weights = sel.choose_top_k(errors_of([[5, 0, 2, 0, 1], [2e-300, 1e-300, 9, 9, 9]]))
    np.testing.assert_allclose(weights[0], [0, 0.5, 0, 0.5, 0])
    np.testing.assert_allclose(weights[1], [1 / 3, 2 / 3, 0, 0, 0])


def test_a_series_with_little_data_takes_the_choice_of_its_class() -> None:
    size = sel.MIN_SERIES
    smooth, lumpy = [9.0, 1, 9.5, 9.5, 9.5], [9.0, 9.5, 1, 9.5, 9.5]
    rows = [smooth] * size + [lumpy] * size + [[9.0, 9.5, 9.5, 1, 9.5]] * 3
    classes = [SMOOTH] * size + [LUMPY] * size + [SMOOTH, LUMPY, SMOOTH]
    weights = sel.choose_top_k(errors_of(rows, scored=[10] * 2 * size + [4, 0, 5], demand_class=classes))

    own = sel.choose_top_k(errors_of(rows))
    np.testing.assert_array_equal(weights[:-3], own[:-3])
    np.testing.assert_array_equal(weights[-1], own[-1])  # half of the periods is enough
    assert np.argmax(weights[-3]) == 1 and np.argmax(weights[-2]) == 2


def test_a_group_weighs_its_series_by_value_and_a_small_one_takes_the_wider() -> None:
    size = sel.MIN_SERIES
    rows = [[9.0, 1, 1.5, 9.5, 9.5]] * (size - 1) + [[90.0, 40, 30, 95, 95]] + [[9.0, 9.5, 9.5, 1, 9.5]] * 2
    scored = [10] * size + [0, 0]
    classes = [SMOOTH] * size + [SMOOTH, LUMPY]
    cheap = sel.choose_top_k(errors_of(rows, scored=scored, demand_class=classes, unit_value=[1.0] * size + [0, 0]))
    dear = [100.0] * (size - 1) + [0.0, 0.0, 0.0]
    valued = sel.choose_top_k(errors_of(rows, scored=scored, demand_class=classes, unit_value=dear))
    assert cheap[-2, 1] / cheap[-2, 2] == pytest.approx((1.5 * (size - 1) + 30) / (size - 1 + 40))
    assert valued[-2, 1] / valued[-2, 2] == pytest.approx(1.5)  # the last smooth series is worth nothing
    assert cheap[-2, 0] == valued[-2, 0] == 0  # the limit holds for a group too: seasonal naive is out
    np.testing.assert_array_equal(valued[-1], valued[-2])  # one lumpy series: the choice of all of them


def test_the_choice_is_the_same_twice_and_in_any_order_of_series() -> None:
    rng = np.random.default_rng(3)
    count = 200
    rows = rng.integers(1, 5, (count, len(NAMES))).astype(float).tolist()  # many ties
    how = {
        "scored": rng.integers(0, 11, count).tolist(),
        "demand_class": rng.integers(0, 5, count).tolist(),
        "value_a": (rng.random(count) < 0.5).tolist(),
        "unit_value": rng.integers(0, 4, count).astype(float).tolist(),
    }
    weights = sel.choose_top_k(errors_of(rows, **how))
    np.testing.assert_array_equal(weights, sel.choose_top_k(errors_of(rows, **how)))
    np.testing.assert_allclose(weights.sum(axis=1), 1)
    assert (np.count_nonzero(weights, axis=1) <= sel.TOP).all()

    order = rng.permutation(count)
    moved = errors_of([rows[k] for k in order], **{name: [values[k] for k in order] for name, values in how.items()})
    np.testing.assert_allclose(sel.choose_top_k(moved), weights[order])


def test_the_names_of_the_members_are_in_one_order() -> None:
    weights = np.array([[0, 0.2, 0.8, 0], [1, 0, 0, 0], [0, 0.9, 0.1, 0]])
    assert sel.members(weights, ("seasonal_naive", "tsb", "ets", "sba")) == ["ets+tsb", "seasonal_naive", "ets+tsb"]


def test_a_rule_whose_weights_do_not_add_up_is_refused() -> None:
    errors = errors_of([[1, 1, 1, 1, 1]])
    for wrong in ([[0.5, 0, 0, 0, 0]], [[2, -1, 0, 0, 0]], [[np.nan, 1, 0, 0, 0]], [[1.0, 0]]):
        with pytest.raises(ValueError):
            sel.check_weights(np.array(wrong, dtype=np.float64), errors)


def chosen_on(whole: object) -> tuple[list[np.ndarray], np.ndarray]:
    """The weights, those without each origin, and the shifts of the average, from the origins before the holdout."""
    known = bt.before_holdout(whole, SETTINGS)  # type: ignore[arg-type]
    count = len(known.quantity)
    scopes = bt.scopes_of(known, np.ones(count))
    cuts = SETTINGS.rolling_cuts(len(whole.periods))  # type: ignore[attr-defined]
    rolling = [bt.forecast_origin(known, cut, SETTINGS, ZOO, CLEANSING) for cut in cuts]
    weights = sel.choose_top_k(bt.rolling_errors(known, rolling, scopes, SETTINGS))
    without = sel.weights_without(known, rolling, scopes, SETTINGS, sel.choose_top_k)
    residuals = [
        calibration.residuals(
            sel.blend(origin.quantiles, used[origin.series]),
            origin.recorded,
            origin.scored,
            origin.scale,
            scopes.demand_class[origin.series],
        )
        for origin, used in zip(rolling, without, strict=True)
    ]
    shifts = calibration.fit((bt.CHOSEN,), [residuals], SETTINGS.quantiles, SETTINGS.horizon)
    return [weights, *without], shifts.shift


def test_changing_the_holdout_changes_no_weight_and_no_shift() -> None:
    whole = random_panel(series=150, periods=60)
    before, shifts = chosen_on(whole)
    whole.quantity[:, -SETTINGS.horizon :] = 1e6
    after, again = chosen_on(whole)
    for one, other in zip(before, after, strict=True):
        np.testing.assert_array_equal(one, other)
    np.testing.assert_array_equal(shifts, again)
    assert shifts.any()


def test_an_origins_residuals_use_weights_learned_without_it() -> None:
    whole = random_panel(series=80, periods=60)
    known = bt.before_holdout(whole, SETTINGS)
    scopes = bt.scopes_of(known, np.ones(80))
    cuts = SETTINGS.rolling_cuts(60)
    rolling = [bt.forecast_origin(known, cut, SETTINGS, ZOO, CLEANSING) for cut in cuts]
    without = sel.weights_without(known, rolling, scopes, SETTINGS, sel.choose_top_k)
    for number, weights in enumerate(without):
        others = [origin for origin in rolling if abs(origin.cut - cuts[number]) >= SETTINGS.horizon]
        others = others or [origin for k, origin in enumerate(rolling) if k != number]
        expected = sel.choose_top_k(bt.rolling_errors(known, others, scopes, SETTINGS))
        np.testing.assert_array_equal(weights, expected)
    # With a step shorter than the horizon, only the origins that forecast none of the same periods are used.
    assert SETTINGS.step < SETTINGS.horizon and len(cuts) == 3
    whole_choice = sel.choose_top_k(bt.rolling_errors(known, rolling, scopes, SETTINGS))
    assert any((weights != whole_choice).any() for weights in without)


ONE_LAG = bt.BacktestSettings(horizon=2, step=2, decision_lag=(2, 2), origins=2)


def origins_with(*misses: list[list[float]]) -> list[bt.Origin]:
    """Origins where nothing is sold and each model of each series (series, model) forecasts what it misses by at the
    decision lag. At the lag before, which decides nothing, every model misses by 100."""
    made = []
    for number, missed in enumerate(misses):
        at_lag = np.array(missed, dtype=np.float64).T  # (model, series)
        count = at_lag.shape[1]
        point = np.stack([np.full_like(at_lag, 100.0), at_lag], axis=2)
        shape = (count, 2)
        made.append(
            bt.Origin(
                10 + 2 * number,
                ("seasonal_naive", "a", "b"),
                np.arange(count),
                point,
                np.empty((*point.shape, 0)),
                np.zeros(shape),
                np.ones(shape, dtype=bool),
                np.ones(count),
            )
        )
    return made


def test_a_series_keeps_its_models_unless_the_new_ones_are_better_by_the_margin() -> None:
    old, new = np.array([0.0, 1, 0]), np.array([0.0, 0, 1])
    # The errors of a and b over both origins: 95 % of the old error is not better by 5 %, a little less is.
    missed = [[200.0, 100, 95], [200, 100, 94.9], [200, 100, 100], [200, 100, 300], [200, 100, 1]]
    rolling = origins_with(missed, missed)
    before = np.tile(old, (5, 1))
    before[4] = 0  # the earlier run does not have the last series
    without = [np.tile(new, (5, 1))] * 2

    kept = sel.keeps(before, without, rolling, ONE_LAG, 0.05)
    np.testing.assert_array_equal(kept, [True, False, True, True, False])
    # Without a margin any gain is enough, and a tie is none.
    np.testing.assert_array_equal(sel.keeps(before, without, rolling, ONE_LAG, 0.0), [False, False, True, True, False])


def test_a_series_with_nothing_scored_keeps_its_models() -> None:
    rolling = origins_with([[9.0, 5, 1]], [[9.0, 5, 1]])
    for origin in rolling:
        origin.scored[:] = False
    kept = sel.keeps(np.array([[0.0, 1, 0]]), [np.array([[0.0, 0, 1]])] * 2, rolling, ONE_LAG, 0.05)
    assert kept.all()


def test_the_new_choice_is_judged_with_the_weights_learned_without_each_origin() -> None:
    # a is best at the first origin and b at the second. Learned without the origin, each choice is the wrong one.
    rolling = origins_with([[9.0, 1, 5]], [[9.0, 5, 1]])
    a, b = np.array([[0.0, 1, 0]]), np.array([[0.0, 0, 1]])
    np.testing.assert_array_equal(sel.average_error(rolling, [b, a], 1, ONE_LAG), [10])
    np.testing.assert_array_equal(sel.average_error(rolling, [a, a], 1, ONE_LAG), [6])
    assert sel.keeps(a, [b, a], rolling, ONE_LAG, 0.05).all()


def test_the_pin_with_more_keys_wins() -> None:
    series = pa.table({"item_code": ["A", "A", "B", "B"], "location_code": ["1", "2", "1", "2"]})
    a, first, both = {"item_code": "A"}, {"location_code": "1"}, {"item_code": "A", "location_code": "2"}
    assert sel.pin_of(series, []).tolist() == [-1] * 4
    assert sel.pin_of(series, [a]).tolist() == [0, 0, -1, -1]  # an item in every location
    assert sel.pin_of(series, [a, first, both]).tolist() == [0, 2, 1, -1]
    assert sel.pin_of(series, [first, a, both]).tolist() == [0, 2, 0, -1]  # as many keys: the first in the list
    assert sel.pin_of(series, [{"item_code": "Z"}, {"item_code": "A", "channel_code": "x"}]).tolist() == [-1] * 4
