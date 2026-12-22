"""A dispatcher's run ends within its execution timeout (issue #271)."""

from horizon.core.workflows import outbox_dispatch as dispatch


def test_a_run_that_starts_its_last_delivery_at_the_limit_ends_within_its_budget() -> None:
    # The last event may start just before RUN_LIMIT; its delivery, the count of its failure and the purge follow.
    worst = dispatch.RUN_LIMIT + dispatch.DELIVERY_WINDOW + dispatch.ACTIVITY_TIMEOUT * 2
    assert worst < dispatch.BUDGET
