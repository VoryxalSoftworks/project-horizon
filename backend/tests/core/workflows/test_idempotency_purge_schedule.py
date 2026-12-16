"""When the daily purge of expired idempotency keys is due (horizon.core.workflows.idempotency_purge)."""

from datetime import UTC, datetime, timedelta, timezone

from horizon.core.workflows.idempotency_purge import EVERY, next_due, workflow_key

DUE = datetime(2026, 12, 16, 3, tzinfo=UTC)


def test_a_purge_on_time_is_due_again_a_day_later() -> None:
    assert next_due(DUE, DUE + timedelta(seconds=5)) == DUE + EVERY


def test_missed_days_run_once() -> None:
    assert next_due(DUE, DUE + timedelta(days=3, hours=2)) == DUE + timedelta(days=4)


def test_the_next_due_time_is_after_now_even_on_the_boundary() -> None:
    assert next_due(DUE, DUE + EVERY) == DUE + 2 * EVERY


def test_the_workflow_key_is_the_due_time_in_utc() -> None:
    local = DUE.astimezone(timezone(timedelta(hours=-3)))
    assert workflow_key(local) == workflow_key(DUE) == "20261216T030000Z"
