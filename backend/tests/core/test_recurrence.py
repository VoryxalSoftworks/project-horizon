"""When a schedule is due (ADR-0020), without a database."""

from __future__ import annotations

from datetime import UTC, datetime, time

import pytest

from horizon.core.recurrence import Recurrence
from horizon.modules.forecasting.domain.schedules import period_start, scheduled_run_id

SAO_PAULO = "America/Sao_Paulo"  # UTC-3, no clock changes
NEW_YORK = "America/New_York"


def test_a_daily_schedule_is_due_at_its_local_time_strictly_after_now() -> None:
    daily = Recurrence("daily", time(6), SAO_PAULO)

    assert daily.next_after(datetime(2026, 12, 14, 8, 59, tzinfo=UTC)) == datetime(2026, 12, 14, 9, tzinfo=UTC)
    assert daily.next_after(datetime(2026, 12, 14, 9, tzinfo=UTC)) == datetime(2026, 12, 15, 9, tzinfo=UTC)


def test_a_weekly_schedule_is_due_on_its_weekday() -> None:
    mondays = Recurrence("weekly", time(6), SAO_PAULO, weekday=0)

    # Sunday 13 Dec 2026, then the Monday after a missed one: one due time, the next one
    assert mondays.next_after(datetime(2026, 12, 13, 12, tzinfo=UTC)) == datetime(2026, 12, 14, 9, tzinfo=UTC)
    assert mondays.next_after(datetime(2026, 12, 30, tzinfo=UTC)) == datetime(2027, 1, 4, 9, tzinfo=UTC)


def test_a_local_time_keeps_its_wall_clock_across_a_clock_change() -> None:
    daily = Recurrence("daily", time(6), NEW_YORK)

    before = daily.next_after(datetime(2027, 3, 13, 12, tzinfo=UTC))  # EST, UTC-5
    after = daily.next_after(datetime(2027, 3, 14, 12, tzinfo=UTC))  # EDT, UTC-4

    assert (before, after) == (datetime(2027, 3, 14, 10, tzinfo=UTC), datetime(2027, 3, 15, 10, tzinfo=UTC))
    # the clocks moved forward at 02:00 on 14 March: 06:00 is then EDT, 10:00 UTC, as on the day after


@pytest.mark.parametrize(
    ("every", "weekday", "zone", "at"),
    [
        ("hourly", None, SAO_PAULO, time(6)),
        ("weekly", None, SAO_PAULO, time(6)),
        ("daily", 2, SAO_PAULO, time(6)),
        ("weekly", 7, SAO_PAULO, time(6)),
        ("daily", None, "Mars/Olympus", time(6)),
        ("daily", None, SAO_PAULO, time(6, tzinfo=UTC)),
    ],
)
def test_a_schedule_that_cannot_be_due_is_refused(every: str, weekday: int | None, zone: str, at: time) -> None:
    with pytest.raises(ValueError):
        Recurrence(every, at, zone, weekday)  # type: ignore[arg-type]


def test_the_as_of_date_is_the_start_of_the_due_dates_period() -> None:
    wednesday = datetime(2026, 12, 16).date()

    assert period_start(wednesday, "week").isoformat() == "2026-12-14"
    assert period_start(wednesday, "month").isoformat() == "2026-12-01"
    assert period_start(wednesday, "day") == wednesday


def test_each_due_time_has_its_own_run_id_and_a_repeat_has_the_same() -> None:
    import uuid

    tenant, monday = uuid.uuid4(), datetime(2026, 12, 14, 9, tzinfo=UTC)
    later = datetime(2026, 12, 21, 9, tzinfo=UTC)

    assert scheduled_run_id(tenant, "default", monday) == scheduled_run_id(tenant, "default", monday)
    assert (
        len(
            {
                scheduled_run_id(tenant, "default", monday),
                scheduled_run_id(tenant, "default", later),
                scheduled_run_id(uuid.uuid4(), "default", monday),
                scheduled_run_id(tenant, "other", monday),
            }
        )
        == 4
    )


def test_a_time_a_clock_change_skips_is_due_an_hour_later_by_the_wall_clock() -> None:
    nightly = Recurrence("daily", time(2, 30), "America/New_York")  # clocks go 02:00 → 03:00 on 2027-03-14

    due = nightly.next_after(datetime(2027, 3, 14, 5, tzinfo=UTC))

    assert due == datetime(2027, 3, 14, 7, 30, tzinfo=UTC)  # 03:30 EDT
    assert nightly.next_after(due) == datetime(2027, 3, 15, 6, 30, tzinfo=UTC)  # 02:30 EDT


def test_a_time_a_clock_change_repeats_is_due_once() -> None:
    nightly = Recurrence("daily", time(1, 30), "America/New_York")  # clocks go 02:00 → 01:00 on 2027-11-07

    first = nightly.next_after(datetime(2027, 11, 7, 4, tzinfo=UTC))

    assert first == datetime(2027, 11, 7, 5, 30, tzinfo=UTC)  # the first 01:30, EDT
    assert nightly.next_after(first) == datetime(2027, 11, 8, 6, 30, tzinfo=UTC)  # not the second 01:30


def test_a_weekly_schedule_keeps_its_local_time_across_a_clock_change() -> None:
    mondays = Recurrence("weekly", time(6), "Europe/Lisbon", weekday=0)  # clocks go forward on 2027-03-28

    before = mondays.next_after(datetime(2027, 3, 20, tzinfo=UTC))

    assert before == datetime(2027, 3, 22, 6, tzinfo=UTC)  # 06:00 WET
    assert mondays.next_after(before) == datetime(2027, 3, 29, 5, tzinfo=UTC)  # 06:00 WEST
