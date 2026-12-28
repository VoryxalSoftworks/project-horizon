"""Forecast value added (issue #32, 05-planning-engine §6), from known numbers."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta

import numpy as np
import pytest

from horizon.modules.planning.domain.edits import Change, Edit, EditStatus, Operation, Span
from horizon.modules.planning.domain.fva import (
    LAST_LOOK,
    OLDEST,
    Awaits,
    Counted,
    LevelResult,
    Turn,
    awaited,
    begins_at,
    counted,
    is_due,
    is_final,
    settles_at,
    turns_of,
)
from horizon.modules.planning.domain.fva_errors import Added, Nodes, Tally, grouped
from horizon.modules.planning.domain.grid import Bucket

MONDAY = date(2027, 1, 4)
P1, P2 = 0, 1  # adjusters, by their place


def column(*values: float) -> np.ndarray:
    return np.array(values, dtype=np.float64)[:, None]


def example() -> tuple[Nodes, Added]:
    """SKUs A to D of one category in one period: C has no record and D is censored, so both are left out."""
    compared = column(1, 1, 0, 0)
    series = Nodes(column(80, 70, 10, 20) * compared, column(100, 50, 0, 5) * compared)
    return series, Added(np.array([0, 1]), np.array([0, 1]), column(30, -30))


def result(nodes: Nodes, added: Added) -> LevelResult:
    tally = Tally(adjusters=2, periods=1)
    tally.add(nodes, added, turns=[P1, P2])
    return tally.result()


def test_the_worked_example() -> None:
    series, added = example()
    sku = result(series, added)
    assert (sku.sold, sku.forecast_error, sku.plan_error) == ((150.0,), (40.0,), (20.0,))
    assert sku.gained == ((10.0,), (10.0,))
    assert [round(100 * one[0] / 150, 2) for one in sku.gained] == [6.67, 6.67]

    category = result(*grouped(series, added, np.zeros(4, dtype=np.int64), 1))
    assert (category.sold, category.forecast_error, category.plan_error) == ((150.0,), (0.0,), (0.0,))
    assert category.gained == ((-30.0,), (30.0,))


def test_a_mistake_that_another_puts_right_is_not_rewarded() -> None:
    """Forecast 100, one adds 50, the other sets it back to 100, and 100 are sold."""
    found = result(Nodes(column(100), column(100)), Added(np.array([0, 1]), np.array([0, 0]), column(50, -50)))
    assert found.gained == ((-50.0,), (50.0,))


def test_nodes_without_an_edit_have_the_error_of_the_forecast() -> None:
    nobody = Added(np.empty(0, np.int64), np.empty(0, np.int64), np.empty((0, 1)))
    found = result(*grouped(Nodes(column(80, 70), column(100, 50)), nobody, np.array([0, 1]), 2))
    assert (found.forecast_error, found.plan_error, found.gained) == ((40.0,), (40.0,), ((0.0,), (0.0,)))


@pytest.mark.parametrize("seed", range(20))
def test_adjusters_add_up_to_the_total(seed: int) -> None:
    random = np.random.default_rng(seed)
    series, periods, turns = 40, 6, 9
    adjusters = random.integers(0, 4, turns)
    nodes = Nodes(random.uniform(0, 100, (series, periods)), random.uniform(0, 100, (series, periods)))
    rows = [(turn, one) for turn in range(turns) for one in range(series) if random.random() < 0.4]
    turn, node = (np.array(one) for one in zip(*rows, strict=True))
    added = Added(turn, node, random.uniform(-40, 40, (len(rows), periods)))
    plan = nodes.forecast.copy()
    np.add.at(plan, node, added.values)
    for groups in (np.arange(series), random.integers(0, 5, series)):
        count = int(groups.max()) + 1
        tally = Tally(adjusters=4, periods=periods)
        tally.add(*grouped(nodes, added, groups, count), turns=adjusters.tolist())
        found = tally.result()
        gained = np.sum(np.array(found.gained), axis=0)
        np.testing.assert_allclose(gained, np.array(found.forecast_error) - np.array(found.plan_error), atol=1e-9)
        # and the plan's error is that of the plan, worked out apart
        sums = np.zeros((count, periods))
        np.add.at(sums, groups, plan - nodes.sold)
        np.testing.assert_allclose(found.plan_error, np.abs(sums).sum(axis=0), atol=1e-9)


def edit(seq: int, by: str, operation: Operation = Operation.DELTA, undoes: int | None = None) -> Edit:
    change = Change(operation, 1.0, (), MONDAY, MONDAY, None)
    now = datetime(2027, 1, 1, tzinfo=UTC)
    return Edit(
        uuid.uuid4(), uuid.uuid4(), seq, 0, change, "why", by, now, EditStatus.APPLIED, 1, 1.0, None, now, undoes
    )


def test_an_undone_edit_counts_for_nobody() -> None:
    lock, unlock = edit(5, "c", Operation.LOCK), edit(6, "c", Operation.UNLOCK, 5)
    edits = [edit(1, "a"), edit(2, "b"), edit(3, "d"), edit(4, "a", Operation.UNDO, 3), lock, unlock, edit(7, "a")]
    adjusters, turns = turns_of(edits)
    assert adjusters == ("a", "b")
    assert turns == (Turn(0, (1,)), Turn(1, (2,)), Turn(0, (7,)))


def test_the_edits_of_one_adjuster_in_a_row_are_one_turn() -> None:
    assert turns_of([edit(1, "a"), edit(2, "a"), edit(3, "b")]) == (("a", "b"), (Turn(0, (1, 2)), Turn(1, (3,))))
    assert turns_of([]) == ((), ())


def at(day: date) -> datetime:
    return begins_at(day)


def test_only_periods_that_ended_and_were_a_prediction_count() -> None:
    weeks = [MONDAY + timedelta(weeks=n) for n in range(60)]
    published = at(MONDAY) - timedelta(days=3)

    def ask(until: datetime, last: date | None = weeks[-1], published: datetime = published) -> Span | None:
        return counted(MONDAY, 52, Bucket.WEEK, published=published, until=until, last=last)

    assert ask(at(weeks[2])) == Span(0, 2)
    assert ask(at(weeks[2]) - timedelta(seconds=1)) == Span(0, 1)  # the second week has not ended
    assert ask(at(weeks[2]), last=weeks[0]) == Span(0, 1)  # nor has the snapshot more
    assert ask(at(weeks[2]), last=None) is None
    assert ask(at(weeks[1]) - timedelta(seconds=1)) is None
    assert ask(at(weeks[4]), published=at(weeks[1]) + timedelta(hours=1)) == Span(2, 2)  # began before it
    assert ask(at(weeks[4]), published=at(weeks[1])) == Span(1, 3)
    assert ask(at(weeks[50])) == Span(0, 13)
    assert counted(MONDAY, 5, Bucket.WEEK, published=published, until=at(weeks[50]), last=weeks[50]) == Span(0, 5)
    months = counted(
        date(2027, 1, 1), 18, Bucket.MONTH, published=published, until=at(date(2028, 1, 1)), last=date(2027, 12, 1)
    )
    assert months == Span(0, 3)


def test_a_plan_is_measured_weekly_until_it_settles_and_once_after_it() -> None:
    settles = settles_at(MONDAY, 52, Bucket.WEEK)
    assert settles == at(MONDAY + timedelta(weeks=13 + 8))
    day = timedelta(days=1)
    before = settles - 20 * day
    assert is_due(settles, None, before) and not is_due(settles, before - 3 * day, before)
    assert is_due(settles, before - 7 * day, before)
    # Measured three days before it settles: what came since is taken once more, and then it is final.
    last = settles - 3 * day
    assert not is_due(settles, last, settles - day) and not is_final(settles, last, settles - day)
    assert is_due(settles, last, settles + day) and not is_final(settles, last, settles + day)
    assert not is_due(settles, settles + day, settles + 2 * day) and is_final(settles, settles + day, settles + 2 * day)
    assert not is_due(settles, last, settles + 7 * day) and is_final(settles, last, settles + 7 * day)
    assert not is_due(settles, None, settles + 7 * day)


def test_no_plan_that_may_be_due_is_too_old_to_look_at() -> None:
    for bucket in (Bucket.DAY, Bucket.WEEK, Bucket.MONTH):
        for first in (MONDAY, date(2027, 7, 1)):
            assert settles_at(first, 400, bucket) + LAST_LOOK < at(first) + OLDEST


def test_why_there_is_no_result() -> None:
    def ask(now: date, published: date = MONDAY - timedelta(days=3), own: Bucket = Bucket.WEEK) -> object:
        return awaited(MONDAY, 52, own, published=at(published), now=at(now))

    week, day = timedelta(weeks=1), timedelta(days=1)
    assert ask(MONDAY) == ask(MONDAY + 6 * day) == (Awaits.PERIOD, MONDAY + week)
    assert ask(MONDAY + week) == (Awaits.DEMAND, None)
    # published in the first week: the second one is the first that counts
    assert ask(MONDAY + week, published=MONDAY + day) == (Awaits.PERIOD, MONDAY + 2 * week)
    assert ask(MONDAY + 2 * week, published=MONDAY + day) == (Awaits.DEMAND, None)
    assert ask(MONDAY + 20 * week, published=MONDAY + 12 * week + day) == (Awaits.PUBLISHED_LATE, None)
    assert ask(MONDAY + 22 * week - day) == (Awaits.DEMAND, None)  # the last look is still to come
    assert ask(MONDAY + 22 * week) == (Awaits.DEMAND_LATE, None)
    assert ask(MONDAY, own=Bucket.MONTH) == (Awaits.PERIOD, date(2027, 2, 1))


def test_nothing_sold_has_no_percentage() -> None:
    nothing = LevelResult((0.0, 0.0), (5.0, 1.0), (2.0, 1.0), ((3.0, 0.0),), Counted((2, 2), (0, 0), (0, 0)))
    assert nothing.total(nothing.plan_error).percent is None
    assert nothing.total(nothing.plan_error).units == 3.0
    some = LevelResult((0.0, 10.0), (5.0, 1.0), (2.0, 1.0), ((3.0, 0.0),), Counted((2, 2), (0, 0), (0, 0)))
    assert some.total(some.gained[0]).percent == pytest.approx(30.0)
    assert some.by_period(some.gained[0])[0].percent is None
