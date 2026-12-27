from datetime import UTC, date, datetime

import pytest

from horizon.core.permissions import DEMAND_PLANNER, MATRIX, ROLES, SUPPLY_PLANNER
from horizon.modules.billing.domain import usage
from horizon.modules.billing.domain.usage import (
    PLANS,
    SEAT_PERMISSIONS,
    SEAT_ROLES,
    InvalidPlan,
    LimitState,
    Meter,
    Subscription,
    check_limit,
    check_plan,
    metered_day,
    monthly_peak,
    next_daily_start,
    next_month,
    thresholds_reached,
)


def test_a_soft_meter_warns_at_80_and_100_percent_and_never_blocks() -> None:
    assert check_limit(Meter.ACTIVE_SERIES, 79, 100) is LimitState.OK
    assert check_limit(Meter.ACTIVE_SERIES, 80, 100) is LimitState.WARNING
    assert check_limit(Meter.ACTIVE_SERIES, 100, 100) is LimitState.LIMIT_REACHED
    assert check_limit(Meter.ACTIVE_SERIES, 10_000, 100) is LimitState.LIMIT_REACHED
    assert check_limit(Meter.ACTIVE_SERIES, 10_000, None) is LimitState.OK  # no plan, nothing to compare


def test_a_hard_meter_warns_before_it_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(usage, "HARD_METERS", frozenset({Meter.ACTIVE_SERIES}))

    states = [check_limit(Meter.ACTIVE_SERIES, used, 100) for used in (50, 80, 99, 100)]

    assert states == [LimitState.OK, LimitState.WARNING, LimitState.WARNING, LimitState.BLOCKED]


def test_thresholds_reached_and_the_monthly_peak() -> None:
    assert thresholds_reached(3_999, 5_000) == ()
    assert thresholds_reached(4_000, 5_000) == (80,)
    assert thresholds_reached(5_000, 5_000) == (80, 100)
    assert monthly_peak([3, 9, 4]) == 9
    assert monthly_peak([]) is None


def test_a_negotiated_limit_replaces_the_plans() -> None:
    since = datetime(2026, 12, 1, tzinfo=UTC)

    assert Subscription("profissional", None, since).limit(Meter.ACTIVE_SERIES) == 50_000
    assert Subscription("enterprise", 400_000, since).limit(Meter.ACTIVE_SERIES) == 400_000


def test_the_roles_that_take_a_seat() -> None:
    assert SEAT_ROLES == {DEMAND_PLANNER, SUPPLY_PLANNER}  # pricing §2: the others are unlimited
    assert not any(MATRIX[role] & SEAT_PERMISSIONS for role in ROLES - SEAT_ROLES)


def test_each_plan_includes_seats_and_no_plan_limits_storage() -> None:
    since = datetime(2026, 12, 1, tzinfo=UTC)
    assert {name: plan.limits[Meter.PLANNER_SEATS] for name, plan in PLANS.items()} == {
        "essencial": 3,
        "profissional": 10,
        "enterprise": 30,
    }
    extra = Subscription("essencial", None, since, planner_seats_limit=5)
    assert (extra.limit(Meter.PLANNER_SEATS), extra.limit(Meter.ACTIVE_SERIES)) == (5, 5_000)
    assert all(Subscription(name, 1, since, None, 1).limit(Meter.STORAGE_BYTES) is None for name in PLANS)
    assert check_limit(Meter.STORAGE_BYTES, 10**15, None) is LimitState.OK
    assert check_limit(Meter.PLANNER_SEATS, 300, 3) is LimitState.LIMIT_REACHED  # never blocked


def test_plans_are_checked() -> None:
    check_plan("essencial", None)
    with pytest.raises(InvalidPlan):
        check_plan("gold", None)
    with pytest.raises(InvalidPlan):
        check_plan("enterprise", 0)
    with pytest.raises(InvalidPlan):
        check_plan("enterprise", None, planner_seats_limit=0)


def test_the_daily_start_counts_the_utc_day_that_ended() -> None:
    assert metered_day(datetime(2026, 12, 19, 3, 0, tzinfo=UTC)) == date(2026, 12, 18)
    assert next_daily_start(datetime(2026, 12, 19, 2, 59, tzinfo=UTC)) == datetime(2026, 12, 19, 3, 0, tzinfo=UTC)
    assert next_daily_start(datetime(2026, 12, 19, 3, 0, tzinfo=UTC)) == datetime(2026, 12, 20, 3, 0, tzinfo=UTC)
    assert next_month(date(2026, 12, 1)) == date(2027, 1, 1)
