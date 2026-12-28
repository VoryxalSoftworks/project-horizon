"""Inventory policies replayed over recorded demand (issue #128)."""

from __future__ import annotations

from datetime import date

import numpy as np
import numpy.typing as npt
import pyarrow as pa
import pytest

from horizon.core.canonical.contracts import Bucket
from horizon.ml import policy_replay
from horizon.ml.panel import CENSORED, MISSING, OBSERVED, Panel, complete_periods
from horizon.ml.policy_replay import Days, Outcome, Supply, Terms, excluded, lead_days, replay, run
from horizon.modules.inventory.application.replenishment import rounded_up

Vector = npt.NDArray[np.float64]
WINDOW = 104


def terms(lead: float = 3, review: float = 7, deviation: float = 0, service: float = 0.95, count: int = 1) -> Terms:
    return Terms(*(np.full(count, value, dtype=np.float64) for value in (lead, deviation, review, service)))


def supply(count: int = 1, minimum: float = np.nan, lot: float = np.nan) -> Supply:
    return Supply(np.full(count, minimum), np.full(count, lot), np.arange(count, dtype=np.uint64))


def by_day(
    demand: list[float],
    level: float,
    of: Terms | None = None,
    supplied: Supply | None = None,
    measured: int = 0,
    counted: list[bool] | None = None,
) -> Outcome:
    """One item-location with a level that never changes, on periods of one day."""
    size = len(demand)
    return run(
        np.array([demand], dtype=np.float64),
        np.array([counted or [True] * size]),
        np.full((1, size), float(level)),
        of or terms(),
        supplied or supply(),
        Days(np.arange(size), np.ones(size), measured, 20_000),
        np.zeros(1),
        rounded_up,
    )


def panel(quantity: npt.ArrayLike, bucket: Bucket = "week") -> Panel:
    values = np.atleast_2d(np.asarray(quantity, dtype=np.float64))
    periods = complete_periods(bucket, date(2026, 11, 2), values.shape[1])
    items = pa.table({"item_code": [f"I{number:05}" for number in range(len(values))]})
    state = np.where(np.isnan(values), MISSING, OBSERVED).astype(np.int8)
    return Panel(items, bucket, periods, values, state)


def sales(count: int = 1, window: int = WINDOW, seed: int = 1) -> npt.NDArray[np.float64]:
    return np.random.default_rng(seed).poisson(70, size=(count, window)).astype(np.float64)


def test_worked_example() -> None:
    """The table of 06 §7: 10 a day for 28 days, a lead time of 3 and a review every 7."""
    for level, limits, orders_of, late, days_waiting, served, stock in (
        (100, (np.nan, np.nan), 70, 0, 0, 3, 1050),
        (90, (np.nan, np.nan), 70, 30, 3, 0, 800),
        (90, (50, 24), 72, 24, 3, 0, 860),
    ):
        found = by_day([10] * 28, level, supplied=supply(1, *limits))
        assert found.orders[0] == 3
        assert (found.demand[0], found.late[0]) == (280, late)
        assert (found.cycles[0], found.served_cycles[0]) == (3, served)
        assert (found.waiting_days[0], found.stock[0], found.days[0]) == (days_waiting, stock, 28)
        assert rounded_up(np.array([70.0]), np.array([limits[0]]), np.array([limits[1]]))[0] == orders_of


def test_the_order_of_a_day() -> None:
    # What arrives serves the same day's demand, and an order of a morning counts the demand of the days before only.
    found = by_day([10, 10, 10, 10], 20, terms(lead=1, review=1))  # two days to cover, and not a third
    assert (found.late[0], found.orders[0], found.stock[0]) == (0, 3, 10)
    at_once = by_day([10, 10, 10, 10], 10, terms(lead=0, review=1))
    assert (at_once.late[0], at_once.orders[0], at_once.cycles[0]) == (0, 3, 3)
    every_day = by_day([10, 10, 10, 10], 20, terms(lead=1, review=0))  # a review period of 0
    assert every_day.orders[0] == 3


def test_waiting_demand_is_served_first() -> None:
    found = by_day([30, 0, 0, 0, 5], 20, terms(lead=2, review=1))
    # Day 0 serves 20 of 30. The 30 ordered on day 1 arrive on day 3: 10 go to who waited, and 20 are left.
    assert (found.late[0], found.waiting_days[0], found.orders[0]) == (10, 3, 1)
    assert found.stock[0] == 20 + 15
    assert (found.cycles[0], found.served_cycles[0]) == (1, 0)


def test_a_review_on_any_day_is_one_a_day() -> None:
    """The replay orders once a day, so a level for the lead time alone would leave every day short."""
    quantity = np.full((1, WINDOW), 70.0)
    for lead in (0.0, 3.0):
        any_day, daily = replay(panel(quantity), quantity, [terms(lead, 0), terms(lead, 1)], supply(), rounded_up)
        assert all(np.array_equal(getattr(any_day, name), getattr(daily, name)) for name in Outcome.__slots__)
        assert any_day.late[0] < 0.01 * any_day.demand[0]


def test_the_levels_learn_from_what_was_recorded_and_the_days_have_the_estimate() -> None:
    quantity = sales(2)
    estimated = quantity.copy()
    estimated[:, 60:70] += 700
    of = terms(10, 7, count=2)
    [plain] = replay(panel(quantity), quantity, [of], supply(2), rounded_up)
    [more] = replay(panel(quantity), estimated, [of], supply(2), rounded_up)
    assert more.demand - plain.demand == pytest.approx(np.full(2, 7000.0))
    assert (more.late > plain.late).all()  # the levels did not see it: ten times the demand is served late
    [seen] = replay(panel(estimated), estimated, [of], supply(2), rounded_up)
    assert (seen.stock > more.stock).all()


def test_a_cycle_that_begins_with_demand_waiting_is_not_served() -> None:
    found = by_day([10, 0, 0, 0, 0, 0], 0, terms(lead=1, review=1), supply())
    assert (found.cycles[0], found.served_cycles[0], found.waiting_days[0]) == (1, 0, 2)
    # Two orders of 10 for the 20 that wait: nobody buys between the receipts, and the second cycle failed too.
    slower = run_two_receipts()
    assert (slower.cycles[0], slower.served_cycles[0]) == (2, 0)


def run_two_receipts() -> Outcome:
    """20 wait from day 0, and the level goes from -10 to 0 on day 3: two orders of 10."""
    levels_by_day = np.array([[0, -10, -10, 0, 0, 0, 0]], dtype=np.float64)
    demand = np.array([[20, 0, 0, 0, 0, 0, 0]], dtype=np.float64)
    days = Days(np.arange(7), np.ones(7), 0, 20_000)
    return run(demand, demand >= 0, levels_by_day, terms(1, 1), supply(), days, np.zeros(1), rounded_up)


def test_the_run_in_is_not_counted() -> None:
    demand = [10.0] * 28
    late = by_day(demand, 90)
    after = by_day(demand, 90, measured=10)
    assert (late.late[0], after.late[0], after.demand[0], after.days[0]) == (30, 20, 180, 18)
    assert after.orders[0] == 2


def test_days_without_a_record_are_not_counted() -> None:
    found = by_day([10, 0, 10, 10], 100, counted=[True, False, True, True])
    assert (found.days[0], found.demand[0], found.stock[0]) == (3, 30, 90 + 80 + 70)


def test_every_policy_meets_the_same_delays() -> None:
    key = np.arange(2000, dtype=np.uint64)
    drawn = lead_days(np.full(2000, 20.0), np.full(2000, 5.0), key, 20_000)
    assert drawn.mean() == pytest.approx(20, abs=0.3) and drawn.std() == pytest.approx(5, abs=0.3)
    assert set(lead_days(np.full(2000, 3.0), np.full(2000, 0.01), key, 20_000)) == {3}
    assert np.array_equal(drawn[7:9], lead_days(np.full(2, 20.0), np.full(2, 5.0), key[7:9], 20_000))
    assert not np.array_equal(drawn, lead_days(np.full(2000, 20.0), np.full(2000, 5.0), key, 20_001))
    assert set(lead_days(np.full(9, 2.5), np.zeros(9), key[:9], 1)) == {3}  # without a deviation: whole days, up
    history = panel(sales(5))
    of = terms(20, 7, 5, count=5)
    first, again = replay(history, history.quantity, [of, of], supply(5), rounded_up)
    assert all(np.array_equal(getattr(first, name), getattr(again, name)) for name in Outcome.__slots__)


def test_an_item_location_has_the_same_numbers_in_a_narrower_scope() -> None:
    quantity = np.concatenate([sales(3), sales(3) * (np.arange(WINDOW) % 3 == 0)])
    of, supplied = terms(12, 7, 4, count=6), supply(6)
    [every] = replay(panel(quantity), quantity, [of], supplied, rounded_up)
    one = Supply(*(getattr(supplied, name)[4:5] for name in Supply.__slots__))
    [alone] = replay(panel(quantity[4:5]), quantity[4:5], [terms(12, 7, 4)], one, rounded_up)
    assert all(getattr(alone, name)[0] == pytest.approx(getattr(every, name)[4]) for name in Outcome.__slots__)


@pytest.mark.parametrize("every", [1, 3])  # steady, and intermittent
def test_later_demand_changes_no_earlier_order(monkeypatch: pytest.MonkeyPatch, every: int) -> None:
    """Demand ten times as high from week 80 on: the levels and the orders up to then stay as they were."""
    quantity = sales(3) * (np.arange(WINDOW) % every == 0)
    other = quantity.copy()
    other[:, 80:] *= 10
    asked: list[tuple[int, list[float]]] = []

    def noted(mean: Vector, deviation: Vector, key: npt.NDArray[np.uint64], day: int) -> npt.NDArray[np.int64]:
        asked.append((day, key.tolist()))
        return lead_days(mean, deviation, key, day)

    quantities: list[Vector] = []

    def rounded(need: Vector, minimum: Vector, lot: Vector) -> Vector:
        quantities.append(rounded_up(need, minimum, lot))
        return quantities[-1]

    monkeypatch.setattr(policy_replay, "lead_days", noted)
    made = []
    for demand in (quantity, other):
        asked.clear()
        quantities.clear()
        replay(panel(demand), demand, [terms(10, 7, count=3)], supply(3), rounded)
        made.append([(day, who, q.tolist()) for (day, who), q in zip(asked, quantities, strict=True)])
    change = int(panel(quantity).periods[80].astype(np.int64))
    before = [[order for order in orders if order[0] <= change] for orders in made]
    assert before[0] and before[0] == before[1]
    assert made[0] != made[1]


def test_a_higher_service_level_holds_more_stock() -> None:
    quantity = sales(40)
    policies = [terms(14, 7, service=level, count=40) for level in (0.6, 0.9, 0.99)]
    low, middle, high = replay(panel(quantity), quantity, policies, supply(40), rounded_up)
    assert low.stock.sum() < middle.stock.sum() < high.stock.sum()
    assert low.late.sum() > middle.late.sum() > high.late.sum()
    reached = [one.served_cycles.sum() / one.cycles.sum() for one in (low, middle, high)]
    assert reached[0] < reached[1] < reached[2] and reached[2] > 0.95
    assert set(low.days) == {364.0}


def test_a_stockout_does_not_teach_low_demand() -> None:
    quantity = sales(1)
    recorded = panel(quantity)
    recorded.quantity[0, 40:50] = 0
    unmarked = policy_replay._levels(recorded, [52], [terms()])
    recorded.state[0, 40:50] = CENSORED
    marked = policy_replay._levels(recorded, [52], [terms()])
    assert marked[0, 0, 0] > unmarked[0, 0, 0]


@pytest.mark.parametrize(("bucket", "window", "days"), [("day", 600, 364), ("month", 30, 365)])
def test_daily_and_monthly_demand(bucket: Bucket, window: int, days: int) -> None:
    quantity = sales(2, window)
    [found] = replay(panel(quantity, bucket), quantity, [terms(10, 7, count=2)], supply(2), rounded_up)
    assert set(found.days) == {float(days)}
    assert found.demand == pytest.approx(quantity[:, -policy_replay.MEASURED[bucket] :].sum(axis=1))


def test_what_cannot_be_replayed_says_why() -> None:
    quantity = sales(6)
    quantity[2, :40] = np.nan  # 12 weeks before the measured ones, which is less than 26
    quantity[3, 52:] = 0
    quantity[4, :22] = np.nan  # 30 weeks: enough for a short interval
    lead = np.array([np.nan, 360, 3, 3, 3, 3], dtype=np.float64)
    of = Terms(lead, np.zeros(6), np.full(6, 7.0), np.full(6, 0.9))
    found = excluded(panel(quantity), quantity, [of])
    assert found.tolist() == ["no_lead_time", "interval_too_long", "short_history", "no_demand", None, None]
    longer = Terms(np.where(np.arange(6) == 4, 60, lead), *(getattr(of, n) for n in Terms.__slots__[1:]))
    assert excluded(panel(quantity), quantity, [of, longer])[4] == "short_history"  # one policy is enough
    short = sales(1, 40)
    assert excluded(panel(short), short, [terms()]).tolist() == ["short_history"]
