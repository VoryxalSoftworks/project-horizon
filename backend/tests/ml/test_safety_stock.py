"""Safety stock and reorder points against values worked out by hand (06-inventory-optimization §4)."""

from __future__ import annotations

import math
from dataclasses import replace

import numpy as np
import pytest

from horizon.ml.safety_stock import (
    HORIZON_TOO_SHORT,
    NO_FORECAST,
    NO_LEAD_TIME,
    Correlation,
    Demand,
    Levels,
    Terms,
    correlation,
    levels,
)

Z90, Z98 = 1.2815515655, 2.0537489106  # of the standard normal


def demand(point: list[list[float]], deviation: float, *, group: list[int] | None = None, days: int = 7) -> Demand:
    """Weekly periods, each with the p10 and p90 of a normal of this deviation."""
    mean = np.array(point, dtype=np.float64)
    count, horizon = mean.shape
    spread = Z90 * deviation
    return Demand(
        point=mean,
        low=mean - spread,
        middle=mean,
        high=mean + spread,
        group=np.arange(count) if group is None else np.array(group),
        simulated=np.zeros(count, dtype=bool),
        days=np.full(horizon, float(days)),
    )


def terms(lead: float, *, deviation: float = 0.0, review: float = 0.0, service: float = 0.98, count: int = 1) -> Terms:
    return Terms(*(np.full(count, value) for value in (lead, deviation, review, service)))


def tied(periods: float = 0.0, series: float = 0.0, count: int = 1) -> Correlation:
    return Correlation(np.full(count, periods), np.full(count, series), np.full(count, "all", dtype=object))


def one(found: Levels) -> dict[str, float]:
    names = ("expected", "lead_time_demand", "deviation", "order_up_to", "safety_stock", "reorder_point")
    return {name: float(getattr(found, name)[0]) for name in names}


def test_constant_lead_time_and_normal_demand_match_the_textbook_formula() -> None:
    # Safety stock = z × σ × √L, with four weeks of mean 1000 and deviation 10. The gamma is nearly normal here.
    found = one(levels(demand([[1000.0] * 6], 10.0), tied(), terms(28)))
    assert found["expected"] == pytest.approx(4000)
    assert found["deviation"] == pytest.approx(20)
    assert found["safety_stock"] == pytest.approx(Z98 * 20, rel=0.01)
    assert found["order_up_to"] == pytest.approx(4000 + found["safety_stock"])
    assert found["reorder_point"] == pytest.approx(found["order_up_to"])  # continuous review: s of (s, Q)


def test_the_review_period_is_protected_too_and_is_not_in_the_reorder_point() -> None:
    found = one(levels(demand([[1000.0] * 6], 10.0), tied(), terms(21, review=7)))
    assert found["expected"] == pytest.approx(4000) and found["lead_time_demand"] == pytest.approx(3000)
    assert found["reorder_point"] == pytest.approx(3000 + found["safety_stock"])


def test_a_variable_lead_time_adds_the_square_of_daily_demand_times_its_variance() -> None:
    # 10 a day for 14 days, σ of a week 5, lead time ± 3 days: 2 × 25 + 10² × 9 = 950.
    found = one(levels(demand([[70.0] * 6], 5.0), tied(), terms(14, deviation=3)))
    assert found["deviation"] == pytest.approx(math.sqrt(950))


def test_periods_that_miss_together_do_not_cancel() -> None:
    weeks = demand([[100.0] * 4], 10.0)
    assert one(levels(weeks, tied(0.0), terms(28)))["deviation"] == pytest.approx(20)
    assert one(levels(weeks, tied(1.0), terms(28)))["deviation"] == pytest.approx(40)
    assert one(levels(weeks, tied(0.5), terms(28)))["deviation"] == pytest.approx(math.sqrt(4 * 100 + 0.5 * 12 * 100))


def test_the_series_of_an_item_location_are_one_demand() -> None:
    customers = demand([[100.0] * 2, [50.0] * 2], 10.0, group=[0, 0])
    apart, together = (one(levels(customers, tied(0.0, series), terms(14))) for series in (0.0, 1.0))
    assert apart["expected"] == together["expected"] == pytest.approx(300)
    assert apart["deviation"] == pytest.approx(math.sqrt(4 * 100))
    assert together["deviation"] == pytest.approx(math.sqrt(2 * 20**2))


def test_a_period_partly_inside_the_interval_counts_for_its_days() -> None:
    found = one(levels(demand([[70.0, 140.0, 7000.0]], 0.0), tied(), terms(10)))
    assert found["expected"] == pytest.approx(70 + 140 * 3 / 7)
    assert found["order_up_to"] == pytest.approx(found["expected"]) and found["safety_stock"] == pytest.approx(0)


def test_a_range_cut_at_zero_takes_its_spread_from_above_the_middle() -> None:
    cut = replace(demand([[10.0]], 0.0), low=np.array([[0.0]]), high=np.array([[10 + Z90 * 20]]))
    assert one(levels(cut, tied(), terms(7)))["deviation"] == pytest.approx(20)


def rare(periods: int) -> Demand:
    """No demand in half the periods or more, and 9 or more in one of ten."""
    nothing = np.zeros((1, periods))
    ones = np.ones((1, periods))
    return Demand(2 * ones, nothing, nothing, 9 * ones, np.zeros(1, dtype=int), np.array([True]), np.full(periods, 7.0))


def test_simulated_demand_has_the_quantiles_it_was_given_and_an_exponential_tail() -> None:
    slope = 9 / math.log(5)  # the tail that goes from the p50 to the p90
    for service, exact in ((0.9, 9.0), (0.98, 9 + slope * math.log(5)), (0.7, 4.5)):
        found = one(levels(rare(1), tied(), terms(7, service=service)))
        assert found["order_up_to"] == pytest.approx(exact, rel=0.06), service
        assert found["safety_stock"] == pytest.approx(found["order_up_to"] - 2)


def test_simulated_periods_that_move_together_add_up_their_quantiles() -> None:
    single = one(levels(rare(3), tied(1.0), terms(7)))["order_up_to"]
    assert one(levels(rare(3), tied(1.0), terms(21)))["order_up_to"] == pytest.approx(3 * single, rel=1e-6)
    assert one(levels(rare(3), tied(0.0), terms(21)))["order_up_to"] < 2.5 * single


def test_a_simulated_lead_time_varies_as_its_deviation_says() -> None:
    # The same demand every day, so all the spread is the lead time's: 10 a day × 4 days.
    steady = replace(demand([[70.0] * 8], 0.0), simulated=np.array([True]))
    found = one(levels(steady, tied(), terms(21, deviation=4)))
    assert found["deviation"] == pytest.approx(40, rel=0.03)
    assert found["order_up_to"] > found["expected"] == pytest.approx(210)


def test_the_same_inputs_always_give_the_same_levels() -> None:
    first, again = (one(levels(rare(6), tied(0.3), terms(20, deviation=5, review=7))) for _ in range(2))
    assert first == again


def test_a_level_that_cannot_be_computed_says_why() -> None:
    weeks = demand([[10.0] * 4] * 3, 1.0)
    found = levels(
        weeks,
        tied(count=4),
        Terms(np.array([np.nan, 28.0, 21.0, 7.0]), np.zeros(4), np.array([7.0, 7.0, 7.0, 7.0]), np.full(4, 0.95)),
    )
    assert found.uncomputed.tolist() == [NO_LEAD_TIME, HORIZON_TOO_SHORT, None, NO_FORECAST]
    assert np.isnan(found.order_up_to).tolist() == [True, True, False, True]
    assert np.isnan(found.safety_stock).tolist() == np.isnan(found.reorder_point).tolist() == [True, True, False, True]


def test_no_demand_needs_no_stock() -> None:
    found = one(levels(demand([[0.0] * 4], 0.0), tied(), terms(14)))
    assert (found["order_up_to"], found["safety_stock"], found["reorder_point"]) == (0, 0, 0)


def noise(series: int, origins: int, lags: int, between: float) -> np.ndarray:
    """Errors of variance 1 whose lags at one origin have this correlation."""
    random = np.random.default_rng(5)
    shared = random.normal(size=(series, origins, 1))
    return math.sqrt(between) * shared + math.sqrt(1 - between) * random.normal(size=(series, origins, lags))


def test_the_correlation_between_periods_is_measured_on_the_backtest() -> None:
    scale = np.logspace(0, 3, 600)  # large series do not weigh more
    errors = noise(600, 4, 6, 0.5) * scale[:, None, None]
    errors[::7, 1, 2:4] = np.nan  # not scored
    alone = correlation(errors, scale, np.arange(600), np.zeros(600, dtype=int), np.arange(600))
    assert alone.periods == pytest.approx(np.full(600, 0.5), abs=0.06)
    assert set(alone.series) == {0.0} and set(alone.basis) == {"demand_class"}


def test_the_correlation_between_customers_is_measured_within_an_item_location() -> None:
    random = np.random.default_rng(6)
    shared = random.normal(size=(400, 1, 4, 3))
    errors = (math.sqrt(0.4) * shared + math.sqrt(0.6) * random.normal(size=(400, 3, 4, 3))).reshape(1200, 4, 3)
    found = correlation(
        errors, np.ones(1200), np.repeat(np.arange(400), 3), np.zeros(1200, dtype=int), np.arange(0, 1200, 3)
    )
    assert found.series[0] == pytest.approx(0.4, abs=0.06) and found.periods[0] == pytest.approx(0, abs=0.05)


def test_a_class_with_few_errors_takes_the_correlation_of_all_and_no_errors_say_independent() -> None:
    errors = noise(301, 4, 6, 0.5)
    classes = np.array([0] * 300 + [1])
    found = correlation(errors, np.ones(301), np.arange(301), classes, np.arange(301))
    assert found.basis[0] == "demand_class" and found.basis[300] == "all"
    assert found.periods[300] == pytest.approx(0.5, abs=0.08)
    none = correlation(None, np.ones(2), np.arange(2), np.zeros(2, dtype=int), np.arange(2))
    assert none.periods.tolist() == none.series.tolist() == [0, 0] and set(none.basis) == {"none"}
