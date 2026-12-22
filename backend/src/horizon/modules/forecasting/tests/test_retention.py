from datetime import UTC, datetime, timedelta

import pytest

from horizon.modules.forecasting.domain.retention import next_weekly_start

SUNDAY_4 = datetime(2026, 12, 20, 4, tzinfo=UTC)


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (datetime(2026, 12, 19, 12, tzinfo=UTC), SUNDAY_4),  # Saturday: the next day
        (SUNDAY_4 - timedelta(seconds=1), SUNDAY_4),
        (SUNDAY_4, SUNDAY_4 + timedelta(days=7)),  # at the start: the week after
        (datetime(2026, 12, 20, 10, tzinfo=UTC), SUNDAY_4 + timedelta(days=7)),
        (datetime(2026, 12, 21, 1, tzinfo=UTC), SUNDAY_4 + timedelta(days=7)),
    ],
)
def test_the_weekly_pass_is_the_next_sunday_at_four_utc(now: datetime, expected: datetime) -> None:
    assert next_weekly_start(now) == expected
