"""ABC by value share and XYZ by forecastability, from values worked out by hand (06-inventory-optimization §5)."""

from __future__ import annotations

from datetime import date

import numpy as np
import numpy.typing as npt
import pyarrow as pa
import pytest

from horizon.ml.backtest import value_class_a
from horizon.ml.panel import CENSORED, MISSING, OBSERVED, Panel, complete_periods
from horizon.ml.segmentation import Limits, by_item_location, segment, value_classes, variation

LIMITS = Limits(a_share=0.8, b_share=0.95, x_limit=0.5, y_limit=1.0)


def panel(
    rows: list[list[float]], keys: dict[str, list[str]] | None = None, state: npt.NDArray[np.int8] | None = None
) -> Panel:
    """Monthly demand, a row per series; NaN is a missing period."""
    quantity = np.array(rows, dtype=np.float64)
    series = pa.table(keys or {"item_code": [f"I{number}" for number in range(len(rows))]})
    found = np.where(np.isnan(quantity), MISSING, OBSERVED).astype(np.int8) if state is None else state
    return Panel(series, "month", complete_periods("month", date(2026, 7, 1), quantity.shape[1]), quantity, found)


def test_classes_follow_the_cumulative_share_of_the_value() -> None:
    # Before each, largest first: 0, 50, 80 (not below 80), 90, 95 (not below 95) of 100.
    assert "".join(value_classes(np.array([5.0, 50.0, 10.0, 30.0, 5.0]), LIMITS)) == "BABAC"


def test_the_item_that_crosses_a_cut_is_in_the_class_before_it() -> None:
    assert "".join(value_classes(np.array([79.0, 15.0, 6.0]), LIMITS)) == "AAB"


def test_an_item_without_value_is_c_even_when_nothing_has_any() -> None:
    assert "".join(value_classes(np.array([10.0, 0.0, np.nan, -3.0]), LIMITS)) == "ACCC"
    assert "".join(value_classes(np.array([0.0, np.nan]), LIMITS)) == "CC"


def test_class_a_is_the_one_accuracy_reports() -> None:
    value = np.random.default_rng(7).lognormal(3, 2, 500)
    assert ((value_classes(value, LIMITS) == "A") == value_class_a(value)).all()


def test_variation_is_the_deviation_over_the_mean() -> None:
    # Mean 10; squares 4 + 4 + 4 + 4 over 3 degrees of freedom.
    found, reason = variation(panel([[8.0, 12.0, 8.0, 12.0]]))
    assert found[0] == pytest.approx((16 / 3) ** 0.5 / 10) and reason[0] is None


def test_a_season_that_repeats_is_forecastable() -> None:
    year = [1.0, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 100]
    found, _ = variation(panel([year * 3]))
    assert found[0] == pytest.approx(0, abs=1e-9)
    once, _ = variation(panel([[*year, *year[:11]]]))  # less than two seasons: the peak cannot be known as one
    assert once[0] > 1


def test_removing_the_season_does_not_flatter_a_series_without_one() -> None:
    """Two seasons leave half of the degrees of freedom: without counting them, noise would look forecastable."""
    noise = np.random.default_rng(3).normal(100, 30, (400, 24))
    found, _ = variation(panel(noise.tolist()))
    assert np.median(found) == pytest.approx(0.3, abs=0.03)


def test_stockouts_and_missing_periods_say_nothing_about_demand() -> None:
    quantity = [[10.0, 0.0, 10.0, np.nan, 10.0, 10.0]]
    state = np.array([[OBSERVED, CENSORED, OBSERVED, MISSING, OBSERVED, OBSERVED]], dtype=np.int8)
    found, reason = variation(panel(quantity, state=state))
    assert found[0] == 0 and reason[0] is None


def test_a_series_that_cannot_be_measured_says_why() -> None:
    found, reason = variation(panel([[np.nan, 5.0, 5.0, 5.0], [0.0, 0.0, 0.0, 0.0], [np.nan] * 4, [-1.0, 0, 0, 0]]))
    assert np.isnan(found).all()
    assert list(reason) == ["short_history", "no_demand", "short_history", "no_demand"]


def test_every_series_gets_one_of_the_nine_segments() -> None:
    demand = panel([[10.0, 10, 10, 10], [2.0, 10, 10, 18], [0.0, 0, 0, 40], [np.nan, np.nan, 1, 1]])
    found = segment(demand, np.array([900.0, 60, 40, np.nan]), LIMITS)
    assert list(found.abc) == ["A", "B", "C", "C"]
    assert list(found.xyz) == ["X", "Y", "Z", "Z"]
    assert found.variation[1] == pytest.approx((128 / 3) ** 0.5 / 10)
    assert list(found.reason) == [None, None, None, "short_history"]


def test_a_limit_belongs_to_the_better_class() -> None:
    demand = panel([[8.0, 12.0, 8.0, 12.0]])
    exact = float(variation(demand)[0][0])
    at = Limits(a_share=0.8, b_share=0.95, x_limit=exact, y_limit=1.0)
    assert segment(demand, np.array([1.0]), at).xyz[0] == "X"


def test_customers_and_channels_add_up_to_the_item_location() -> None:
    keys = {"customer_code": ["1", "1", "2"], "item_code": ["A", "B", "A"], "location_code": ["L", "L", "L"]}
    rows = [[1.0, 2.0, np.nan, 4.0], [5.0, 5.0, 5.0, 5.0], [10.0, np.nan, np.nan, 40.0]]
    state = np.array([[1, 1, 0, 1], [1, 1, 1, 1], [1, 0, 0, 2]], dtype=np.int8)
    total, (value,) = by_item_location(panel(rows, keys, state), np.array([7.0, np.nan, np.nan]))
    assert total.series.to_pydict() == {
        "item_code": ["A", "B"],
        "location_code": ["L", "L"],
    }
    assert total.state.tolist() == [[OBSERVED, OBSERVED, MISSING, CENSORED], [OBSERVED] * 4]
    np.testing.assert_array_equal(total.quantity, [[11.0, 2.0, np.nan, 44.0], [5.0, 5.0, 5.0, 5.0]])
    np.testing.assert_array_equal(value, [7.0, np.nan])


def test_demand_recorded_twice_counts_once() -> None:
    """An order and its invoice are one demand: each item-location uses the first type it has."""
    keys = {"demand_type": ["invoice", "invoice", "order"], "item_code": ["A", "B", "A"]}
    total, (value,) = by_item_location(panel([[9.0], [3.0], [10.0]], keys), np.array([90.0, 30.0, 100.0]))
    assert total.series.to_pydict() == {"item_code": ["A", "B"], "demand_type": ["order", "invoice"]}
    assert total.quantity.tolist() == [[10.0], [3.0]] and value.tolist() == [100.0, 30.0]
