"""What to buy, from known numbers (issue #46, 06-inventory-optimization §6)."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import numpy as np
import pytest

from horizon.modules.inventory.application.replenishment import (
    Orders,
    PlanDemand,
    Policy,
    Stock,
    orders,
    rounded_up,
)
from horizon.modules.inventory.domain.errors import InvalidOrderQuantity
from horizon.modules.inventory.domain.recommendations import check_quantity, order_quantity

NAN = float("nan")
TODAY = 7.0  # the second week of the plan


def one(value: float) -> Any:  # noqa: ANN401 - an array
    return np.array([value])


PLAN = PlanDemand(np.full((1, 12), 70.0), np.full(12, 7.0))
STOCK = Stock(one(120), one(15), one(5), one(40), one(20), one(0), one(0))
POLICY = Policy(one(10), one(7), one(153), one(34), one(NAN), one(NAN), one(np.inf))


def bought(plan: PlanDemand = PLAN, stock: Stock = STOCK, policy: Policy = POLICY, balance_day: float = 4) -> Orders:
    return orders(plan, stock, policy, balance_day=balance_day, today=TODAY)


@pytest.mark.parametrize(("minimum", "quantity"), [(50, 96), (100, 120)])
def test_worked_example(minimum: float, quantity: float) -> None:
    """The one of 06-inventory-optimization §6."""
    found = bought(policy=replace(POLICY, minimum=one(minimum), lot=one(24)))
    assert found.order_up_to[0] == pytest.approx(207.78, abs=0.005)
    assert found.reorder_point[0] == pytest.approx(137.78, abs=0.005)
    assert found.position[0] == 130
    assert found.need[0] == pytest.approx(77.78, abs=0.005)
    assert found.quantity[0] == quantity
    assert found.stockout[0] == TODAY + 13
    assert found.below_reorder_point[0]
    assert found.proposed[0]


@pytest.mark.parametrize(
    ("need", "minimum", "lot", "quantity"),
    [
        (77.78, None, None, 78),
        (77.78, 100, None, 100),
        (77.78, 100, 30, 120),
        (90, None, 30, 90),
        (0.3, None, 0.1, 0.3),  # 0.3 / 0.1 is 2.9999999999999996
        (0.7, None, 0.1, 0.7),  # and 0.7 / 0.1 is 6.999999999999999
        (1.2, 0.5, 0.5, 1.5),
        (3, 0, 5, 5),
    ],
)
def test_rounding(need: float, minimum: float | None, lot: float | None, quantity: float) -> None:
    assert order_quantity(need, minimum, lot) == quantity
    absent = [NAN if value is None else value for value in (minimum, lot)]
    assert rounded_up(one(need), one(absent[0]), one(absent[1]))[0] == quantity
    check_quantity(quantity, minimum, lot)


@pytest.mark.parametrize("quantity", [0, -24, 25, 24, NAN, float("inf")])
def test_a_quantity_that_the_supplier_would_not_take(quantity: float) -> None:
    with pytest.raises(InvalidOrderQuantity):
        check_quantity(quantity, 48, 24)


def test_a_more_variable_lead_time_buys_more() -> None:
    """The run puts it in the safety stock, and so in the level (`horizon.ml.safety_stock`)."""
    varying = replace(POLICY, safety_stock=one(60))
    assert bought(policy=varying).need[0] > bought().need[0]


def test_without_a_need_nothing_is_proposed() -> None:
    found = bought(stock=replace(STOCK, on_hand=one(120 + 78)))
    assert not found.proposed[0]
    assert not found.recently[0]


def test_what_is_ordered_is_not_proposed_again() -> None:
    told = bought(stock=replace(STOCK, ours_shown=one(96), ours_unshown=one(500)))
    assert told.position[0] == 130 + 96  # the file says what is on order, so only what it cannot know is added
    assert not told.proposed[0]
    untold = bought(stock=replace(STOCK, on_order=one(NAN), ours_shown=one(0), ours_unshown=one(120)))
    assert untold.position[0] == 130 - 20 + 120
    assert not untold.proposed[0]


def test_an_order_waits_for_the_next_review_unless_stock_is_low() -> None:
    enough = replace(STOCK, on_hand=one(150))  # position 160: above the reorder point, below the level
    recent = replace(POLICY, since_order=one(3))
    waiting = bought(stock=enough, policy=recent)
    assert waiting.recently[0]
    assert not waiting.proposed[0]
    assert bought(stock=enough, policy=replace(POLICY, since_order=one(7))).proposed[0]
    assert bought(policy=recent).proposed[0]  # 130, below it


def test_stock_cases() -> None:
    assert not bought(stock=replace(STOCK, on_hand=one(NAN))).proposed[0]  # no balance is not zero
    assert not bought(policy=replace(POLICY, safety_stock=one(NAN))).proposed[0]
    absent = bought(stock=replace(STOCK, allocated=one(NAN), blocked=one(NAN), in_transit=one(NAN)))
    assert absent.position[0] == 120 + 20 - 30
    short = bought(stock=replace(STOCK, on_hand=one(0), allocated=one(80)))
    assert short.position[0] == -80 - 5 + 60 - 30
    assert short.stockout[0] == TODAY


def test_demand_outside_the_plans_periods() -> None:
    plan = PlanDemand(np.array([[70.0, 140.0]]), np.array([7.0, 7.0]))
    days = {-7: -70, 0: 0, 3.5: 35, 7: 70, 10.5: 140, 14: 210, 21: 315}  # past the end: 15 a day, the average
    for day, total in days.items():
        assert plan.cumulative(one(day))[0] == pytest.approx(total)
        if day >= 0 and total:
            assert plan.day_of(one(total))[0] == pytest.approx(day)
    assert PlanDemand(np.zeros((1, 2)), np.array([7.0, 7.0])).day_of(one(1))[0] == np.inf


def test_demand_that_the_run_did_not_expect() -> None:
    """The plan adds demand to an item that the run forecast at zero: its level is that demand and the safety stock."""
    found = bought(policy=replace(POLICY, expected=one(0), safety_stock=one(3)))
    assert found.order_up_to[0] == 173
    assert found.reorder_point[0] == 103


def test_a_forecast_close_to_zero_does_not_multiply_the_safety_stock_without_end() -> None:
    found = bought(policy=replace(POLICY, expected=one(0.01), safety_stock=one(3)))
    assert found.order_up_to[0] == 170 + 3 * 3  # and not 170 / 0.01 times the level
