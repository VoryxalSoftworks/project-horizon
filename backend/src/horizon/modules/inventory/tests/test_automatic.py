"""When a purchase calculation starts by itself (issue #553)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from uuid import UUID

import pytest

from horizon.modules.inventory.domain.automatic import Inputs, Wanted, is_new, may_start_at

NOON = datetime(2026, 12, 29, 12, tzinfo=UTC)
PLAN, OTHER = UUID(int=1), UUID(int=2)
OLD, NEW = UUID(int=11), UUID(int=12)
DAY = date(2026, 12, 28)


def minutes(count: float) -> timedelta:
    return timedelta(minutes=count)


def test_events_close_together_wait_for_the_last() -> None:
    assert may_start_at(Wanted(NOON, NOON), None) == NOON + minutes(10)
    assert may_start_at(Wanted(NOON, NOON + minutes(7)), None) == NOON + minutes(17)


def test_a_stream_of_events_waits_an_hour_at_most() -> None:
    assert may_start_at(Wanted(NOON, NOON + minutes(50)), None) == NOON + minutes(60)
    assert may_start_at(Wanted(NOON, NOON + minutes(300)), None) == NOON + minutes(60)


def test_it_waits_while_somebody_decides() -> None:
    wanted = Wanted(NOON, NOON)
    assert may_start_at(wanted, NOON + minutes(5)) == NOON + minutes(35)
    assert may_start_at(wanted, NOON + minutes(90)) == NOON + minutes(120)  # each decision starts them again
    assert may_start_at(wanted, NOON - minutes(200)) == NOON + minutes(10)  # one that is long over holds nothing


def test_it_waits_eight_hours_at_most() -> None:
    wanted = Wanted(NOON, NOON + minutes(1))
    assert may_start_at(wanted, NOON + timedelta(hours=7, minutes=45)) == NOON + timedelta(hours=8)
    assert may_start_at(wanted, NOON + timedelta(hours=20)) == NOON + timedelta(hours=8)


@pytest.mark.parametrize(
    ("now", "new"),
    [
        (Inputs(PLAN, 3, OLD, DAY), False),
        (Inputs(OTHER, 3, OLD, DAY), True),
        (Inputs(PLAN, 4, OLD, DAY), True),
        (Inputs(PLAN, 3, NEW, DAY), True),  # a correction of the same day
        (Inputs(PLAN, 3, NEW, DAY - timedelta(days=1)), False),  # a late file of an earlier day
        (Inputs(PLAN, 3, None, None), False),  # nobody told of balances yet
    ],
)
def test_only_another_plan_or_newer_balances_are_new(now: Inputs, new: bool) -> None:
    assert is_new(now, Inputs(PLAN, 3, OLD, DAY)) is new
    assert is_new(now, None)  # nothing was calculated yet
