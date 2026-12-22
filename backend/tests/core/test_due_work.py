from __future__ import annotations

from datetime import timedelta

from horizon.core.schedules import LEASE, MAX_BACKOFF, backoff


def test_a_start_that_keeps_failing_waits_longer_each_time_up_to_a_day() -> None:
    waits = [backoff(attempts) for attempts in range(10)]

    assert waits[:3] == [LEASE, LEASE * 2, LEASE * 4]
    assert waits == sorted(waits) and waits[-1] == MAX_BACKOFF == timedelta(days=1)
