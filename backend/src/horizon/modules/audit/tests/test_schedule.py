"""When the daily audit run is due (08 §10)."""

from datetime import UTC, datetime, timedelta

import pytest

from horizon.modules.audit.application.integrity import SEAL_GRACE, last_closed_day
from horizon.modules.audit.domain.schedule import next_daily_audit


@pytest.mark.parametrize(
    ("after", "due"),
    [
        ("2026-12-17T00:30:00+00:00", "2026-12-17T01:15:00+00:00"),
        ("2026-12-17T01:15:00+00:00", "2026-12-18T01:15:00+00:00"),  # strictly after: a run does not make itself due
        ("2026-12-17T22:30:00-03:00", "2026-12-19T01:15:00+00:00"),  # 01:30 UTC on the 18th
    ],
)
def test_a_run_is_due_once_a_day(after: str, due: str) -> None:
    assert next_daily_audit(datetime.fromisoformat(after)) == datetime.fromisoformat(due)


def test_yesterday_is_closed_at_the_run_even_on_a_clock_ten_minutes_behind() -> None:
    due = next_daily_audit(datetime(2026, 12, 17, tzinfo=UTC))
    assert due - timedelta(minutes=10) > datetime(2026, 12, 17, tzinfo=UTC) + SEAL_GRACE
    assert last_closed_day(due - timedelta(minutes=10)).isoformat() == "2026-12-16"
