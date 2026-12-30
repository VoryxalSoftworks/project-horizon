"""When a mail is tried again, and that a run of the workflow fits its budget."""

from __future__ import annotations

from datetime import timedelta

from horizon.modules.notifications.application.delivery import Outcome
from horizon.modules.notifications.domain.notices import (
    MAX_AGE,
    MAX_ATTEMPTS,
    TOPICS,
    URGENT_TOPIC,
    wait_after,
)
from horizon.modules.notifications.workflows import mail


def test_eight_attempts_wait_longer_each_time_over_about_a_day() -> None:
    waits = [wait_after(attempt) for attempt in range(1, MAX_ATTEMPTS)]

    assert MAX_ATTEMPTS == 8
    assert waits == sorted(waits) and waits[0] == timedelta(minutes=1)
    assert timedelta(hours=20) < sum(waits, timedelta()) < timedelta(hours=26)
    assert sum(waits, timedelta()) < MAX_AGE  # a mail is never too old for its own attempts
    assert wait_after(MAX_ATTEMPTS) > timedelta()  # due once more, to be ended if it was interrupted


def test_a_run_that_starts_its_last_mail_at_the_limit_ends_within_its_budget() -> None:
    assert mail.RUN_LIMIT + 3 * mail.ACTIVITY_WINDOW <= mail.BUDGET  # that mail, a read and the purge


def test_the_workflow_knows_the_outage_by_its_name() -> None:
    assert Outcome.SERVER_DOWN.value == mail.SERVER_DOWN


def test_the_event_of_urgent_purchases_is_the_one_inventory_writes() -> None:
    from horizon.modules.inventory import api as inventory  # noqa: PLC0415 - needs the ml group

    assert URGENT_TOPIC == inventory.URGENT_TOPIC


def test_the_events_are_the_ones_forecasting_writes() -> None:
    from horizon.modules.forecasting import api as forecasting  # noqa: PLC0415 - needs the ml group

    assert set(TOPICS) == {forecasting.COMPLETED_TOPIC, forecasting.FAILED_TOPIC}
