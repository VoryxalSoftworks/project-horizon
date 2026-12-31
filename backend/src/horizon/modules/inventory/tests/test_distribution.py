"""What to move and what to buy in a network, from known numbers (issue #127, 06-inventory-optimization §6)."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

import numpy as np
import pytest

from horizon.modules.inventory.application.distribution import (
    BY_CENTRE,
    BY_ROUTE,
    NONE,
    OUTSIDE,
    Centres,
    Supply,
    supply,
    tree,
    within_limits,
)
from horizon.modules.inventory.application.replenishment import PlanDemand, Policy, Stock, orders

NAN = float("nan")
WEEKS = 30


@dataclass
class Place:
    """An item-location: its plan a day, its terms and its stock."""

    daily: float = 0
    lead: float = 2
    review: float = 7
    safety: float = 0
    lot: float = NAN
    minimum: float = NAN
    on_hand: float = 0
    on_order: float = 0
    since_order: float = np.inf
    promised: float = 0
    sells: bool = True


def planned(places: dict[str, Place], source: dict[str, str]) -> dict[str, Any]:
    """The supply of one item, by location."""
    names = list(places)
    number = {name: place for place, name in enumerate(names)}
    above = np.array([number[source[name]] if name in source else NONE for name in names])
    keys, network = tree(lambda keys: above[keys], np.arange(len(names)), len(names))
    assert keys.tolist() == list(range(len(names)))
    found = supplied(list(places.values()), network)
    return {
        name: {field: getattr(found, field)[row] for field in Supply.__dataclass_fields__}
        for name, row in number.items()
    }


def supplied(rows: list[Place], network: Any, today: float = 0, balance_day: float = 0) -> Supply:  # noqa: ANN401
    def each(name: str) -> Any:  # noqa: ANN401 - an array
        return np.array([getattr(row, name) for row in rows], dtype=np.float64)

    sells, daily = each("sells") == 1, each("daily")
    plan = PlanDemand(np.where(sells, daily, 0)[:, None] * np.full((1, WEEKS), 7.0), np.full(WEEKS, 7.0))
    none = np.zeros(len(rows))
    stock = Stock(each("on_hand"), none, none, none, each("on_order"), none, none)
    expected = np.where(sells, daily, 0) * (each("lead") + each("review"))
    policy = Policy(
        *(each("lead"), each("review"), expected, each("safety")), each("minimum"), each("lot"), each("since_order")
    )
    return supply(plan, stock, policy, network, Centres(each("promised"), sells), balance_day=balance_day, today=today)


CENTRE = Place(lead=14, lot=48, on_hand=90, on_order=200)
A, B = Place(10, safety=20, lot=12, on_hand=30), Place(5, safety=12, lot=6, on_hand=27)
SOURCE = {"A": "C", "B": "C"}


def test_worked_example() -> None:
    found = planned({"A": A, "B": B, "C": CENTRE}, SOURCE)
    assert [found[name]["order_up_to"] for name in "AB"] == [110, 57]
    assert [found[name]["need"] for name in "AB"] == [80, 30]
    assert [found[name]["requested"] for name in "AB"] == [84, 30]
    assert [found[name]["quantity"] for name in "AB"] == [60, 30]
    assert [found[name]["reorder_point"] for name in "AB"] == [40, 22]
    centre = found["C"]
    assert centre["order_up_to"] == pytest.approx(300 + 138 + 35.627705, abs=1e-5)
    assert centre["position"] == 290
    assert (centre["need"], centre["quantity"]) == (pytest.approx(183.627705, abs=1e-5), 192)
    assert centre["stockout"] == pytest.approx(290 / 15)

    urgent_first = np.array([found["A"]["quantity"], found["B"]["quantity"]])
    lots, limit = np.array([12.0, 6.0]), np.zeros(2, dtype=np.int64)
    gets, cut = within_limits(urgent_first, lots, lots, limit, limit - 1, {0: 80 - 10})
    assert (gets.tolist(), cut.tolist()) == ([60, 6], [0, BY_CENTRE])


def test_without_a_network_nothing_changes() -> None:
    """Rows without sources get what `orders` works out for them."""
    random = np.random.default_rng(7)
    count = 200
    plan = PlanDemand(random.uniform(0, 50, (count, 12)), np.full(12, 7.0))

    def some(high: float, absent: float) -> Any:  # noqa: ANN401 - an array
        return np.where(random.random(count) < absent, NAN, random.uniform(0, high, count))

    told = [some(300, share) for share in (0.1, 0.5, 0.5, 0.5, 0.5)]
    stock = Stock(told[0], told[1], told[2], told[3], told[4], some(40, 0), some(40, 0))
    lead, review = np.floor(some(30, 0)), np.floor(some(15, 0))
    since = np.where(random.random(count) < 0.3, 3.0, np.inf)
    policy = Policy(lead, review, some(400, 0), some(60, 0.1), some(80, 0.5), some(20, 0.5) + 1, since)
    _, network = tree(lambda keys: np.full(len(keys), NONE), np.arange(count), count)
    centres = Centres(np.zeros(count), np.ones(count, dtype=bool))
    alone = orders(plan, stock, policy, balance_day=3, today=5)
    found = supply(plan, stock, policy, network, centres, balance_day=3, today=5)
    here = found.known
    assert 100 < here.sum() < count
    for name in ("position", "reorder_point", "order_up_to", "need", "stockout", "below_reorder_point", "recently"):
        np.testing.assert_allclose(getattr(found, name)[here], getattr(alone, name)[here], atol=1e-6, err_msg=name)
    np.testing.assert_array_equal(found.quantity, np.where(alone.proposed & here, alone.quantity, 0))


def test_three_levels_pass_demand_up() -> None:
    """A national centre covers what the regional ones will ask for, whose orders come before they get theirs."""
    store = Place(10, lead=2, review=7, on_hand=90)
    places = {"S1": store, "S2": store, "REGION": Place(lead=5, on_hand=1000), "TOP": Place(lead=20, on_hand=0)}
    found = planned(places, {"S1": "REGION", "S2": "REGION", "REGION": "TOP"})
    # Each store has what it needs today, and asks for 10 a day from now on.
    assert found["S1"]["requested"] == 0
    assert found["REGION"]["order_up_to"] == 2 * 10 * (5 + 7)
    assert found["REGION"]["need"] < 0
    # In 27 days the region covers 27 + 12 days of both stores, 780, and has 1000.
    assert found["TOP"]["order_up_to"] == 0
    places["REGION"] = replace(places["REGION"], on_hand=100)
    found = planned(places, {"S1": "REGION", "S2": "REGION", "REGION": "TOP"})
    assert found["REGION"]["requested"] == 140
    assert found["REGION"]["quantity"] == 0  # nothing is at the top yet
    assert found["TOP"]["quantity"] == 2 * 10 * 39 - 100
    assert found["TOP"]["reorder_point"] == 2 * 10 * (20 + 12) - 100


def test_a_centre_that_only_ships_is_not_counted_twice() -> None:
    ships = replace(CENTRE, daily=15, on_hand=0, on_order=0, lot=NAN)
    double = planned({"A": A, "B": B, "C": ships}, SOURCE)["C"]["order_up_to"]
    once = planned({"A": A, "B": B, "C": replace(ships, sells=False)}, SOURCE)["C"]["order_up_to"]
    assert double - once == 15 * 21


def test_short_stock_is_shared_by_level() -> None:
    """Each is filled to the same share of its level, a centre's own customers as one more."""
    stores = {"E": Place(10, on_hand=0), "H": Place(10, on_hand=45), "F": Place(10, on_hand=80), "D": Place(0)}
    centre = Place(on_hand=60, lead=14)
    source = {name: "C" for name in stores}
    found = planned({**stores, "C": centre}, source)
    # Levels of 90: 60 brings the first two to 52.5, below the third, in whole units.
    assert [found[name]["quantity"] for name in "EHFD"] == [53, 7, 0, 0]
    sells = planned({**stores, "C": replace(centre, daily=10)}, source)
    # Its own 210 for 21 days fill at the same rate: 0.31 of each level, less than what H has.
    assert [sells[name]["quantity"] for name in "EHFD"] == [18, 0, 0, 0]


def test_lots_and_minimums() -> None:
    small, large = Place(10, lot=5), Place(10, lot=40, minimum=50)
    found = planned({"S": small, "L": large, "C": Place(on_hand=100)}, {"S": "C", "L": "C"})
    # Half of 100 each: 50 in lots of 5, and nothing below two lots of 40. Then 50 are left, too few for two lots.
    assert (found["S"]["requested"], found["L"]["requested"]) == (90, 120)
    assert (found["S"]["quantity"], found["L"]["quantity"]) == (90, 0)
    found = planned({"S": small, "L": large, "C": Place(on_hand=160)}, {"S": "C", "L": "C"})
    assert (found["S"]["quantity"], found["L"]["quantity"]) == (80, 80)


def test_a_lot_that_is_no_round_number_is_never_given_too_often() -> None:
    """Lots are counted: rounded quantities that are added up fall behind, and one lot more would seem to fit."""
    for lot in (1 / 3, 1 / 12, 1 / 7):
        small, whole = Place(1, lot=lot, on_hand=-3.6), Place(20, lot=1000)
        found = planned({"S": small, "W": whole, "C": Place(on_hand=100)}, {"S": "C", "W": "C"})["S"]
        assert found["requested"] == found["quantity"] == pytest.approx(np.ceil(12.6 / lot - 1e-9) * lot, abs=1e-6)


def test_missing_data() -> None:
    none = Place(10, on_hand=NAN)
    found = planned({"A": A, "N": none, "C": replace(CENTRE, on_hand=NAN)}, {"A": "C", "N": "C"})
    assert (found["A"]["requested"], found["A"]["quantity"], found["A"]["source_held"]) == (84, 0, False)
    assert not found["N"]["known"] and not found["C"]["known"]
    # A store without a balance or without levels counts at its centre with its demand, as if it were at its level.
    for unknown in (none, Place(10, lead=NAN, safety=NAN, on_hand=5)):
        found = planned({"N": unknown, "C": replace(CENTRE, on_hand=0, on_order=0)}, {"N": "C"})
        assert (found["C"]["order_up_to"], found["N"]["quantity"]) == (210, 0)
    # A centre without a lead time buys nothing, and sends what it has.
    found = planned({"A": A, "C": Place(lead=NAN, safety=NAN, on_hand=500)}, {"A": "C"})
    assert (found["A"]["quantity"], found["C"]["quantity"], found["C"]["known"]) == (84, 0, False)


def test_what_was_promised_is_not_there() -> None:
    free = replace(CENTRE, on_hand=200)
    assert planned({"A": A, "C": free}, {"A": "C"})["A"]["quantity"] == 84
    promised = planned({"A": A, "C": replace(free, promised=150)}, {"A": "C"})
    assert promised["A"]["quantity"] == 48
    assert promised["C"]["position"] == 200 + 200 - 150


def test_a_location_that_has_just_got_one_waits() -> None:
    waits = Place(10, safety=20, on_hand=60, since_order=3)
    found = planned({"A": waits, "C": replace(CENTRE, on_hand=500)}, {"A": "C"})["A"]
    assert (found["need"], found["requested"], found["quantity"], found["recently"]) == (50, 0, 0, True)
    urgent = planned({"A": replace(waits, on_hand=30), "C": replace(CENTRE, on_hand=500)}, {"A": "C"})["A"]
    assert (urgent["quantity"], urgent["recently"]) == (80, False)


def test_one_source_gives_one_suggestion() -> None:
    """What the stores lack is moved to them, and bought once, by their centre."""
    empty = {name: Place(10, on_hand=0) for name in ("S1", "S2")}
    found = planned({**empty, "C": Place(lead=7, on_hand=0)}, {"S1": "C", "S2": "C"})
    assert [found[name]["quantity"] for name in ("S1", "S2")] == [0, 0]
    assert found["C"]["quantity"] == 2 * 10 * (9 + 14)
    stocked = planned({**empty, "C": Place(lead=7, on_hand=460)}, {"S1": "C", "S2": "C"})
    assert [stocked[name]["quantity"] for name in ("S1", "S2", "C")] == [90, 90, 0]


def test_an_item_may_have_another_source() -> None:
    """Item 0 follows the network, item 1 has another centre, item 2 is bought at the store, and item 3 names a centre
    that the network does not have. Centres that no row names are added."""
    store, dry, cold = 0, 1, 2
    named = {0: dry, 1: cold, 2: NONE, 3: OUTSIDE}

    def source(keys: Any) -> Any:  # noqa: ANN401 - arrays
        return np.array([named[key // 3] if key % 3 == store else NONE for key in keys.tolist()], dtype=np.int64)

    keys, network = tree(source, np.arange(4) * 3 + store, 3)
    assert keys.tolist() == [0, 3, 6, 9, 1, 5]
    assert network.parent.tolist() == [4, 5, NONE, NONE, NONE, NONE]
    assert network.level.tolist() == [1, 1, 0, 0, 0, 0]
    assert network.outside.tolist() == [False, False, False, True, False, False]


def test_a_cycle_of_one_item_leaves_the_others() -> None:
    """Of item 1, locations 0 and 1 supply each other, and 2 is below them."""
    sources = {0: [1, 3, 1, NONE], 1: [1, 0, 1, NONE]}

    def source(keys: Any) -> Any:  # noqa: ANN401 - arrays
        return np.array([sources[key // 4][key % 4] for key in keys.tolist()], dtype=np.int64)

    _, network = tree(source, np.arange(8), 4)
    assert network.level.tolist() == [2, 1, 2, 0, -1, -1, -1, 0]
    found = supplied([Place(10)] * 8, network)
    assert found.known.tolist() == [True] * 4 + [False] * 3 + [True]
    assert found.quantity[4:7].tolist() == [0, 0, 0]
    assert found.quantity[7] == 90


def test_more_levels_than_a_network_may_have_get_nothing() -> None:
    keys, network = tree(lambda keys: keys - 1, np.array([7]), 8)
    assert network.level[0] == -1 and (network.level == -1).all()
    _, whole = tree(lambda keys: keys - 1, np.arange(8), 8)
    assert whole.level.tolist() == [0, 1, 2, 3, 4, -1, -1, -1]


def test_shares_never_exceed_the_stock() -> None:
    """Over many random networks: whole lots, no more than was asked for or is there, and nothing left over that a
    store still wants and could get."""
    random = np.random.default_rng(127)
    short = 0
    for _ in range(300):
        stores = int(random.integers(1, 12))
        rows = [
            Place(
                float(random.integers(0, 20)),
                lead=float(random.integers(0, 10)),
                safety=float(random.integers(-5, 30)),
                lot=float(random.choice([NAN, 1, 6, 0.5, 48])),
                minimum=float(random.choice([NAN, 10, 60])),
                on_hand=float(random.integers(-10, 120)),
            )
            for _ in range(stores)
        ]
        sells = random.random() < 0.3
        centre = Place(float(sells * random.integers(1, 30)), on_hand=float(random.integers(0, 400)))
        above = np.append(np.full(stores, stores), NONE)
        network = tree(above.__getitem__, np.arange(stores + 1), stores + 1)
        found = supplied([*rows, centre], network[1])
        gets, wanted = found.quantity[:stores], found.requested[:stores]
        lots = np.array([1.0 if np.isnan(row.lot) else row.lot for row in rows])
        least = np.maximum(lots, np.ceil(np.array([np.nan_to_num(row.minimum) for row in rows]) / lots) * lots)
        assert (gets <= wanted + 1e-6).all()
        assert gets.sum() <= centre.on_hand + 1e-6
        np.testing.assert_allclose(gets / lots, np.round(gets / lots), atol=1e-6)
        assert ((gets == 0) | (gets >= least - 1e-6)).all()
        if (gets < wanted).any():
            short += 1
            if not sells:
                left = centre.on_hand - gets.sum()
                step = np.where(gets > 0, lots, least)
                assert (step[gets < wanted - 1e-6] > left - 1e-6).all()
    assert short > 50


def test_capacity_goes_to_the_most_urgent() -> None:
    """A transfer that no longer fits is passed over, and the next one gets what is left."""
    quantity, lot = np.array([50.0, 40.0, 30.0, 8.0]), np.array([10.0, 40.0, 5.0, 1.0])
    one = np.zeros(4, dtype=np.int64)
    gets, cut = within_limits(quantity, lot, lot, one, one - 1, {0: 72})
    assert gets.tolist() == [50, 0, 20, 2]
    assert cut.tolist() == [0, BY_CENTRE, BY_CENTRE, BY_CENTRE]
    gets, _ = within_limits(quantity, lot, np.array([10.0, 40, 25, 1]), one, one - 1, {0: 72})
    assert gets.tolist() == [50, 0, 0, 8]
    gets, _ = within_limits(quantity, lot, lot, one, one - 1, {0: -5})  # more was accepted than the limit allows
    assert gets.tolist() == [0, 0, 0, 0]


def test_a_route_and_a_centre_limit_hold_together() -> None:
    quantity, lot = np.full(4, 30.0), np.ones(4)
    centre, route = np.array([0, 0, 0, -1]), np.array([1, 1, -1, -1])
    gets, cut = within_limits(quantity, lot, lot, centre, route, {0: 70, 1: 40})
    assert gets.tolist() == [30, 10, 30, 30]
    assert cut.tolist() == [0, BY_ROUTE, 0, 0]
    gets, cut = within_limits(quantity, lot, lot, centre, route, {0: 35, 1: 40})
    assert gets.tolist() == [30, 5, 0, 30]
    assert cut.tolist() == [0, BY_CENTRE, BY_CENTRE, 0]


def test_centre_and_route_limits_in_different_units_hold_together() -> None:
    """A centre may send 100 kg, and one of its routes 2 pallets. The first item weighs 2 kg and has 10 on a pallet, the
    second 0.5 kg and 40, the third 4 kg, and it goes by another route."""
    quantity, lot = np.array([15.0, 60.0, 30.0]), np.array([5.0, 10.0, 1.0])
    centre, route = np.zeros(3, dtype=np.int64), np.array([1, 1, -1])
    takes = np.array([2.0, 0.5, 4.0]), np.array([1 / 10, 1 / 40, 1.0])
    gets, cut = within_limits(quantity, lot, lot, centre, route, {0: 100, 1: 2}, takes)
    assert gets.tolist() == [15, 20, 15]  # 1.5 and 0.5 pallets; 30, 10 and 60 kg
    assert cut.tolist() == [0, BY_ROUTE, BY_CENTRE]
    gets, cut = within_limits(quantity, lot, lot, centre, route, {0: 34, 1: 2}, takes)
    assert gets.tolist() == [15, 0, 1]  # a lot of the second is 5 kg, and 4 are left
    assert cut.tolist() == [0, BY_CENTRE, BY_CENTRE]
