from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta

import pytest

from horizon.core.canonical.contracts import Bucket
from horizon.modules.forecasting.domain.inventory_health import Balances


@pytest.mark.parametrize(
    ("bucket", "day", "last_good"),
    [
        ("day", date(2026, 12, 1), date(2026, 12, 9)),
        ("week", date(2026, 12, 7), date(2026, 12, 21)),
        ("month", date(2026, 12, 1), date(2027, 1, 8)),
    ],
)
def test_balances_are_old_a_period_and_a_week_after_their_day(bucket: Bucket, day: date, last_good: date) -> None:
    balances = Balances(uuid.uuid4(), day, bucket, datetime(2026, 12, 1, tzinfo=UTC))
    assert not balances.old(day)
    assert not balances.old(last_good)
    assert balances.old(last_good + timedelta(days=1))
