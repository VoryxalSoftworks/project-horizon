"""Stockouts found from inventory (issue #230): a period without stock that sold less than its expected demand is
censored, for classification and for cleansing alike."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta

import numpy as np
import pyarrow as pa
import pytest
from test_cleansing import AS_OF, panel

from horizon.core.canonical.contracts import INVENTORY_SNAPSHOT
from horizon.core.canonical.validation import arrow_schema
from horizon.ml.classification import CLASSES, Classification, classify
from horizon.ml.cleansing import STOCKOUT, CleansingSettings, cleanse, training_target
from horizon.ml.panel import CENSORED, MISSING, OBSERVED, Panel
from horizon.ml.stockouts import (
    IN_STOCK,
    NO_BALANCE,
    OUT_OF_STOCK,
    RAN_OUT,
    StockBuilder,
    find_stockouts,
    had_none,
    mark_stockouts,
    not_sold,
    with_stockouts,
)

WEEKS = 30
STEADY = [10.0 + n % 2 for n in range(WEEKS)]


def balances(rows: list[tuple[str, str, date, float]]) -> pa.Table:
    records = [
        {"item_code": item, "location_code": location, "snapshot_date": day, "on_hand": on_hand}
        for item, location, day, on_hand in rows
    ]
    return pa.Table.from_pylist(records, schema=arrow_schema(INVENTORY_SNAPSHOT))


def week(panel_: Panel, index: int) -> date:
    return date.fromisoformat(str(panel_.periods[index]))


def stock_of(panel_: Panel, *tables: pa.Table) -> np.ndarray:
    builder = StockBuilder(panel_)
    for table in tables:
        builder.add(table)
    return builder.build()


def test_zero_stock_with_low_sales_is_censored() -> None:
    quantity = [STEADY[:], STEADY[:]]
    quantity[0][20] = quantity[1][20] = 2.0
    demand = panel(quantity)
    stock = stock_of(demand, balances([("S0", "01", week(demand, 20), 0.0), ("S1", "01", week(demand, 20), 5.0)]))
    found = find_stockouts(demand, stock)
    assert found.nonzero() == (np.array([0]), np.array([20]))

    censored = with_stockouts(demand, found)
    assert censored.state[0, 20] == CENSORED and censored.state[1, 20] == OBSERVED
    corrections = cleanse(censored, classify(censored))
    stockouts = corrections.where(corrections.reason == STOCKOUT)
    assert list(zip(stockouts.series, stockouts.period, strict=True)) == [(0, 20)]
    assert 9 < stockouts.corrected[0] < 12 and stockouts.recorded[0] == 2.0


def test_zero_stock_with_sales_up_to_the_expected_demand_is_not() -> None:
    quantity = [STEADY[:]]
    quantity[0][21] = 14.0  # above its expected 11: stock arrived early in the week
    demand = panel(quantity)
    stock = stock_of(demand, balances([("S0", "01", week(demand, 21), 0.0)]))
    assert not find_stockouts(demand, stock).any()


def test_found_stockouts_change_the_class() -> None:
    quantity = [STEADY[:]]
    for index in range(0, WEEKS, 3):  # every third week empty shelves and nothing sold
        quantity[0][index] = 0.0
    demand = panel(quantity)
    assert CLASSES[classify(demand).code[0]] in ("intermittent", "lumpy")
    rows = [("S0", "01", week(demand, index), 0.0) for index in range(0, WEEKS, 3)]
    found = find_stockouts(demand, stock_of(demand, balances(rows)))
    assert found.sum() == WEEKS // 3
    assert CLASSES[classify(with_stockouts(demand, found)).code[0]] == "smooth"


def test_balances_after_the_as_of_date_are_ignored() -> None:
    demand = panel([STEADY])
    later = [("S0", "01", AS_OF + timedelta(days=7 * n), 0.0) for n in range(3)]  # AS_OF's week has not ended
    stock = stock_of(demand, balances(later))
    assert (stock == NO_BALANCE).all()


def test_series_without_balances_are_unchanged() -> None:
    quantity = [STEADY[:], STEADY[:]]
    quantity[1][20] = 0.0
    demand = panel(quantity)
    stock = stock_of(demand, balances([("S0", "01", week(demand, 20), 0.0), ("other", "01", week(demand, 20), 0.0)]))
    found = find_stockouts(demand, stock)
    assert not found[1].any()
    np.testing.assert_array_equal(with_stockouts(demand, found).state[1], demand.state[1])


def test_without_a_location_in_the_grain_every_location_must_be_empty() -> None:
    quantity = [STEADY[:]]
    quantity[0][10] = quantity[0][20] = 1.0
    demand = panel(quantity)  # the grain is the item alone
    stock = stock_of(
        demand,
        balances([("S0", "01", week(demand, 10), 0.0), ("S0", "02", week(demand, 10), 4.0)]),
        balances([("S0", "01", week(demand, 20), 0.0), ("S0", "02", week(demand, 20), 0.0)]),
    )
    assert stock[0, 10] == IN_STOCK and stock[0, 20] == OUT_OF_STOCK
    assert find_stockouts(demand, stock).nonzero()[1].tolist() == [20]


def test_with_a_location_in_the_grain_each_series_has_its_own_stock() -> None:
    quantity = np.array([STEADY, STEADY])
    quantity[:, 20] = 1.0
    series = pa.table({"item_code": ["S0", "S0"], "location_code": ["01", "02"]})
    base = panel(quantity)
    demand = Panel(series, base.bucket, base.periods, base.quantity, base.state)
    stock = stock_of(demand, balances([("S0", "01", week(demand, 20), 0.0), ("S0", "02", week(demand, 20), 3.0)]))
    assert stock[:, 20].tolist() == [OUT_OF_STOCK, IN_STOCK]


def test_a_period_with_any_empty_balance_had_no_stock() -> None:
    demand = panel([[10.0] * WEEKS], bucket="week")
    monday = week(demand, 20)
    rows = [("S0", "01", monday + timedelta(days=day), 0.0 if day == 3 else 5.0) for day in range(7)]
    assert had_none(stock_of(demand, balances(rows)))[0, 20]


def test_missing_periods_are_never_marked() -> None:
    quantity = [STEADY[:]]
    quantity[0][20] = np.nan
    demand = panel(quantity)
    stock = stock_of(demand, balances([("S0", "01", week(demand, 20), 0.0)]))
    assert not find_stockouts(demand, stock).any()


def test_a_negative_balance_does_not_hide_stock_elsewhere() -> None:
    demand = panel([STEADY])
    rows = [("S0", "01", week(demand, 20), -5.0), ("S0", "02", week(demand, 20), 5.0)]
    assert stock_of(demand, balances(rows))[0, 20] == IN_STOCK


def test_nothing_is_found_when_stockouts_are_not_corrected() -> None:
    quantity = [STEADY[:]]
    quantity[0][20] = 2.0
    demand = panel(quantity)
    stock = stock_of(demand, balances([("S0", "01", week(demand, 20), 0.0)]))
    asked = CleansingSettings(stockouts=False)
    assert not find_stockouts(demand, stock, asked).any()


def test_without_empty_shelves_the_classes_are_not_computed(monkeypatch: pytest.MonkeyPatch) -> None:
    demand = panel([STEADY])
    stock = stock_of(demand, balances([("S0", "01", week(demand, 20), 4.0)]))

    def never(_: Panel) -> Classification:
        raise AssertionError("classified without a reason to")

    monkeypatch.setattr("horizon.ml.stockouts.classify", never)
    assert not find_stockouts(demand, stock).any()


# ---- long stockouts (#354) --------------------------------------------------------------------------------- #


def long_stockout(first: int, last: int, sold: float = 0.0) -> tuple[Panel, np.ndarray]:
    """Three years of a steady item, without stock from week `first` to before week `last`, when it sold `sold`."""
    quantity = 10.0 + np.arange(156) % 2
    quantity[first:last] = sold
    stock = np.full((1, 156), IN_STOCK, dtype=np.int8)
    stock[0, first:last] = OUT_OF_STOCK
    return panel(quantity[None]), stock


@pytest.mark.parametrize("sold", [0.0, 3.0])
@pytest.mark.parametrize(("first", "last"), [(40, 66), (130, 156), (0, 26)])
def test_a_long_stockout_is_found_in_full(first: int, last: int, sold: float) -> None:
    demand, stock = long_stockout(first, last, sold)
    marked, classes, found = mark_stockouts(demand.with_stock(stock))
    assert found.nonzero()[1].tolist() == list(range(first, last))
    assert CLASSES[classes.code[0]] == "smooth"
    target = training_target(marked, cleanse(marked, classes))
    assert 0.75 < target[0, first:last].mean() / 10.5 < 1.25

    by_tenant = replace(demand, state=np.where(found, CENSORED, demand.state).astype(np.int8))
    np.testing.assert_array_equal(target, training_target(by_tenant, cleanse(by_tenant, classify(by_tenant))))


def test_a_normal_week_inside_a_long_stockout_is_not_marked() -> None:
    demand, stock = long_stockout(40, 66)
    demand.quantity[0, 50] = 14.0  # a delivery sold out before the week's balance
    found = find_stockouts(demand, stock)
    assert found.nonzero()[1].tolist() == [week for week in range(40, 66) if week != 50]


@pytest.mark.parametrize(("in_stock", "found"), [(0, False), (3, False), (4, True)])
def test_a_series_almost_never_in_stock_has_nothing_to_compare_with(in_stock: int, found: bool) -> None:
    demand, stock = long_stockout(in_stock, 156, sold=2.0)
    assert find_stockouts(demand, stock).any() == found


# ---- balances rarer than the demand periods (#363) --------------------------------------------------------- #


def rare_balances(first: int = 40, last: int = 66, level: float | None = None) -> tuple[Panel, np.ndarray]:
    """`long_stockout`, with a balance every fourth week only. `level` is what a week with stock sells."""
    demand, stock = long_stockout(first, last)
    if level is not None:
        demand.quantity[demand.quantity > 0] = level
    stock[0, np.arange(156) % 4 != 0] = NO_BALANCE
    return demand, stock


def found_weeks(demand: Panel, stock: np.ndarray) -> list[int]:
    weeks: list[int] = find_stockouts(demand, stock).nonzero()[1].tolist()
    return weeks


def test_a_long_stockout_is_found_with_a_balance_every_fourth_week() -> None:
    demand, stock = rare_balances(40, 66)
    marked, classes, found = mark_stockouts(demand.with_stock(stock))
    assert found.nonzero()[1].tolist() == list(range(40, 65))  # week 64 has the last empty balance
    assert CLASSES[classes.code[0]] == "smooth"
    target = training_target(marked, cleanse(marked, classes))
    assert 0.75 < target[0, 40:65].mean() / 10.5 < 1.25


@pytest.mark.parametrize("sold", [1.0, 14.0])
def test_a_sale_between_two_empty_balances_leaves_the_gap_as_recorded(sold: float) -> None:
    demand, stock = rare_balances()
    demand.quantity[0, 50] = sold  # a delivery came after the balance of week 48 and was gone by week 52's
    assert found_weeks(demand, stock) == [week for week in range(40, 65) if week not in (49, 50, 51)]


def test_a_balance_with_stock_ends_the_stretch() -> None:
    demand, stock = rare_balances()
    stock[0, 52] = IN_STOCK
    assert found_weeks(demand, stock) == [*range(40, 49), *range(56, 65)]


@pytest.mark.parametrize("recorded", [np.nan, -2.0])
def test_a_missing_period_or_a_return_leaves_the_gap_as_recorded(recorded: float) -> None:
    demand, stock = rare_balances()
    demand.quantity[0, 50] = recorded
    state = np.where(np.isfinite(demand.quantity), demand.state, MISSING).astype(np.int8)
    assert found_weeks(replace(demand, state=state), stock) == [w for w in range(40, 65) if w not in (49, 50, 51)]


@pytest.mark.parametrize("sold", [16.0, 20.0])
@pytest.mark.parametrize("week", [48, 50])  # with a balance of its own, and between two
def test_a_normal_week_between_empty_balances_is_not_marked(week: int, sold: float) -> None:
    demand, stock = rare_balances(level=16.0)  # every week with stock sells 16, so 16 is expected
    demand.quantity[0, week] = sold
    weeks = found_weeks(demand, stock)
    assert week not in weeks and {40, 44, 52, 56, 60, 64} <= set(weeks)


@pytest.mark.parametrize(
    ("mixed", "monday", "friday", "filled"),
    [(10, 0.0, 5.0, False), (10, 5.0, 0.0, True), (14, 0.0, 5.0, True), (14, 5.0, 0.0, False)],
)
def test_the_balances_nearest_to_a_gap_decide_it(mixed: int, monday: float, friday: float, filled: bool) -> None:
    """Weeks 10 and 14 have empty balances, and one of the two also has a balance with stock."""
    quantity = 10.0 + np.arange(156) % 2
    quantity[10:15] = 0.0
    demand = panel(quantity[None])
    rows = [("S0", "01", week(demand, 24 - mixed), 0.0)]
    rows += [("S0", "01", week(demand, mixed) + timedelta(days=day), left) for day, left in ((0, monday), (4, friday))]
    expected = [10, 11, 12, 13, 14] if filled else [10, 14]
    one, other = balances(rows[:2]), balances(rows[2:])
    assert found_weeks(demand, stock_of(demand, one, other)) == expected
    assert found_weeks(demand, stock_of(demand, other, one)) == expected  # whatever the order of the files


def test_nothing_is_filled_before_the_first_empty_balance_or_after_the_last() -> None:
    demand, stock = long_stockout(60, 100)
    demand.quantity[0, :10] = demand.quantity[0, 146:] = 0.0
    stock[:] = NO_BALANCE
    stock[0, [70, 80]] = OUT_OF_STOCK
    assert found_weeks(demand, stock) == list(range(70, 81))


def test_a_gap_reaches_the_first_and_the_last_period() -> None:
    demand, stock = long_stockout(0, 5)
    demand.quantity[0, 151:] = 0.0
    stock[:] = NO_BALANCE
    stock[0, [0, 4, 151, 155]] = OUT_OF_STOCK
    demand.quantity[0, 5] = 10.0
    assert found_weeks(demand, stock) == [*range(5), *range(151, 156)]


def test_gaps_of_different_series_do_not_mix() -> None:
    (one, stock), (other, other_stock) = rare_balances(40, 66), rare_balances(80, 90)
    demand = panel(np.vstack([one.quantity, other.quantity]))
    found = find_stockouts(demand, np.vstack([stock, other_stock]))
    assert [row.nonzero()[0].tolist() for row in found] == [list(range(40, 65)), list(range(80, 89))]


def test_a_panel_without_stock_comes_back_as_it_is() -> None:
    demand, _ = rare_balances()
    marked, classes, found = mark_stockouts(demand)
    assert marked is demand and not found.any()
    np.testing.assert_array_equal(classes.code, classify(demand).code)
    unknown = np.full(demand.state.shape, NO_BALANCE, dtype=np.int8)
    assert not find_stockouts(demand, unknown).any()


# ---- items that are no longer sold (#361) ------------------------------------------------------------------ #


def ended(item: str = "S0", last_day: date | None = None) -> pa.Table:
    return pa.table({"item_code": [item], "last_day_sold": pa.array([last_day], pa.date32())})


def found_in(demand: Panel, stock: np.ndarray, items: pa.Table) -> list[int]:
    known = demand.with_stock(stock)
    marked, classes, found = mark_stockouts(known.with_not_sold(not_sold(known, items)))
    target = training_target(marked, cleanse(marked, classes))
    kept = ~found & (demand.quantity == 0)
    np.testing.assert_array_equal(target[kept], demand.quantity[kept])  # what is not found stays as recorded
    return [int(period) for period in found.nonzero()[1]]


@pytest.mark.parametrize("dated", [True, False])
def test_an_item_no_longer_sold_is_not_out_of_stock(dated: bool) -> None:
    demand, stock = long_stockout(130, 156)
    assert found_in(demand, stock, ended("other")) == list(range(130, 156))
    assert found_in(demand, stock, ended(last_day=week(demand, 129) if dated else None)) == []


def test_the_last_day_sold_ends_a_stockout() -> None:
    demand, stock = long_stockout(130, 156)
    last_day = week(demand, 140) + timedelta(days=2)  # its week is still one of sales
    assert found_in(demand, stock, ended(last_day=last_day)) == list(range(130, 141))


@pytest.mark.parametrize("dated", [True, False])
def test_a_stockout_before_the_end_of_sales_is_still_found(dated: bool) -> None:
    demand, stock = long_stockout(130, 156)
    demand.quantity[0, 40:66], stock[0, 40:66] = 0.0, OUT_OF_STOCK
    assert found_in(demand, stock, ended(last_day=week(demand, 129) if dated else None)) == list(range(40, 66))


def test_without_a_last_day_the_end_is_the_last_run_without_stock() -> None:
    demand, stock = long_stockout(100, 156)
    demand.quantity[0, 110], stock[0, 110] = 5.0, NO_BALANCE  # a sale that no balance explains
    stock[0, 120] = NO_BALANCE  # nothing sold: it does not end the run
    stock[0, 105] = RAN_OUT  # some stock that week
    known = demand.with_stock(stock)
    assert not_sold(known, ended()).nonzero()[1].tolist() == list(range(111, 156))
    stock[0, 130] = RAN_OUT
    assert not_sold(known.with_stock(stock), ended()).nonzero()[1].tolist() == list(range(131, 156))


def test_a_return_after_the_end_of_sales_does_not_move_it() -> None:
    demand, stock = long_stockout(100, 156)
    demand.quantity[0, 140], stock[0, 140] = -1.0, NO_BALANCE
    assert not_sold(demand.with_stock(stock), ended()).nonzero()[1].tolist() == list(range(100, 156))


def test_periods_between_balances_after_the_end_are_not_filled() -> None:
    demand, stock = long_stockout(130, 156)
    stock[0, [n for n in range(130, 156) if n % 4]] = NO_BALANCE  # one balance in four weeks (#363)
    assert found_in(demand, stock, ended("other")) == list(range(132, 153))
    assert found_in(demand, stock, ended()) == []


def test_every_series_of_an_item_ends_with_it() -> None:
    base, stock = long_stockout(130, 156)
    series = pa.table({"item_code": ["S0", "S0", "S1"], "location_code": ["01", "02", "01"]})
    demand = Panel(series, base.bucket, base.periods, np.repeat(base.quantity, 3, 0), np.repeat(base.state, 3, 0))
    mask = not_sold(demand.with_stock(np.repeat(stock, 3, 0)), ended())
    assert mask.sum(axis=1).tolist() == [26, 26, 0]


# ---- items not launched yet (#388) ------------------------------------------------------------------------- #

NONE_ENDED = pa.table({"item_code": pa.array([], pa.string()), "last_day_sold": pa.array([], pa.date32())})


def launched(day: date, item: str = "S0") -> pa.Table:
    return pa.table({"item_code": [item], "launch_date": pa.array([day], pa.date32())})


def found_with(demand: Panel, stock: np.ndarray, launches: pa.Table, items: pa.Table = NONE_ENDED) -> list[int]:
    known = demand.with_stock(stock)
    marked, classes, found = mark_stockouts(known.with_not_sold(not_sold(known, items, launches)))
    target = training_target(marked, cleanse(marked, classes))
    kept = ~found & (demand.quantity == 0)
    np.testing.assert_array_equal(target[kept], demand.quantity[kept])
    return [int(period) for period in found.nonzero()[1]]


def test_the_time_before_a_launch_is_not_a_stockout() -> None:
    demand, stock = long_stockout(0, 26)
    assert found_with(demand, stock, launched(week(demand, 26), "other")) == list(range(26))
    assert found_with(demand, stock, launched(week(demand, 26))) == []


@pytest.mark.parametrize(("days", "first"), [(-1, 9), (0, 10), (6, 10), (7, 11)])
def test_the_period_with_the_launch_can_be_a_stockout(days: int, first: int) -> None:
    demand, stock = long_stockout(0, 26)
    launch = week(demand, 10) + timedelta(days=days)
    assert found_with(demand, stock, launched(launch)) == list(range(first, 26))


def test_a_stockout_after_the_launch_is_found_in_full() -> None:
    demand, stock = long_stockout(0, 26)
    demand.quantity[0, 60:90], stock[0, 60:90] = 0.0, OUT_OF_STOCK
    assert found_with(demand, stock, launched(week(demand, 26))) == list(range(60, 90))


def test_a_stockout_that_starts_the_window_is_found_in_full() -> None:
    demand, stock = long_stockout(0, 26)
    for launch in (week(demand, 0), week(demand, 0) - timedelta(days=400)):
        assert found_with(demand, stock, launched(launch)) == list(range(26))


def test_a_launch_and_an_end_of_sales_go_together() -> None:
    demand, stock = long_stockout(0, 20)
    for first, last in ((60, 70), (130, 156)):
        demand.quantity[0, first:last], stock[0, first:last] = 0.0, OUT_OF_STOCK
    for last_day in (week(demand, 129), None):
        assert found_with(demand, stock, launched(week(demand, 20)), ended(last_day=last_day)) == list(range(60, 70))


def test_an_item_launched_after_the_history_has_no_stockout() -> None:
    demand, stock = long_stockout(130, 156)
    after = week(demand, 155) + timedelta(days=7)
    assert found_with(demand, stock, launched(after)) == []
    assert found_with(demand, stock, launched(after - timedelta(days=1))) == [155]


def test_a_month_ends_before_a_launch_on_the_first_day_of_the_next() -> None:
    periods = np.array(["2026-01-01", "2026-02-01", "2026-03-01"], dtype="datetime64[D]")
    series, zeros = pa.table({"item_code": ["S0"]}), np.zeros((1, 3))
    demand = Panel(series, "month", periods, zeros, np.full((1, 3), OBSERVED, dtype=np.int8))
    known = demand.with_stock(np.full((1, 3), OUT_OF_STOCK, dtype=np.int8))
    for day, before in ((date(2026, 2, 28), 1), (date(2026, 3, 1), 2), (date(2026, 3, 31), 2), (date(2026, 4, 1), 3)):
        assert not_sold(known, NONE_ENDED, launched(day)).sum() == before


def test_every_series_of_an_item_starts_with_it() -> None:
    base, stock = long_stockout(0, 26)
    series = pa.table({"item_code": ["S0", "S0", "S1"], "location_code": ["01", "02", "01"]})
    demand = Panel(series, base.bucket, base.periods, np.repeat(base.quantity, 3, 0), np.repeat(base.state, 3, 0))
    mask = not_sold(demand.with_stock(np.repeat(stock, 3, 0)), NONE_ENDED, launched(week(base, 26)))
    assert mask.sum(axis=1).tolist() == [26, 26, 0]
