"""When somebody is told of a deadline (issue #45)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

from horizon.core.deadlines import AHEAD, Phase, event_id, first_look, look

DUE = datetime(2030, 3, 10, 12, tzinfo=UTC)
MINUTE = timedelta(minutes=1)


def test_the_first_look_is_a_day_before_or_now_when_less_is_left() -> None:
    assert first_look(DUE, DUE - timedelta(days=9)) == DUE - AHEAD
    assert first_look(DUE, DUE - AHEAD) == DUE - AHEAD
    assert first_look(DUE, DUE - MINUTE) == DUE - MINUTE  # the notice of a day still holds
    assert look(DUE, first_look(DUE, DUE - MINUTE)) == (Phase.SOON, DUE)
    assert first_look(DUE, DUE + MINUTE) == DUE  # reopened after it: it has passed


def test_each_phase_is_told_in_its_time() -> None:
    assert look(DUE, DUE - AHEAD - MINUTE) == (None, DUE - AHEAD)
    assert look(DUE, DUE - AHEAD) == (Phase.SOON, DUE)
    assert look(DUE, DUE - MINUTE) == (Phase.SOON, DUE)
    assert look(DUE, DUE) == (Phase.PASSED, None)
    assert look(DUE, DUE + timedelta(days=3)) == (Phase.PASSED, None)  # after an outage only what still holds


def test_a_phase_has_one_event_in_each_round_and_for_each_deadline() -> None:
    one = event_id("task.1", 1, DUE, Phase.SOON)
    assert one == event_id("task.1", 1, DUE.astimezone(timezone(timedelta(hours=-3))), Phase.SOON)
    others = {
        event_id("task.2", 1, DUE, Phase.SOON),
        event_id("task.1", 2, DUE, Phase.SOON),
        event_id("task.1", 1, DUE + MINUTE, Phase.SOON),
        event_id("task.1", 1, DUE, Phase.PASSED),
    }
    assert len({one, *others}) == 5
