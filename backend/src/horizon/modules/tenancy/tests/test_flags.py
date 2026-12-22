"""Feature flag definitions (issue #80)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import get_args

import pytest

from horizon.core.settings import Environment
from horizon.modules.tenancy.domain import flags
from horizon.modules.tenancy.domain.errors import FlagNotFound
from horizon.modules.tenancy.domain.flags import Flag

LATER = date(2099, 1, 1)
REVIEW = Flag("forecasting.review", "forecasting", LATER, "the review screen", frozenset({"local", "ci"}))
OPT_IN = Flag("planning.scenarios", "planning", LATER, "scenarios", tenant_choice=True)


def test_no_flag_is_past_its_expiry() -> None:
    """The CI check: an expired flag fails the backend check until it is removed or extended."""
    assert flags.problems(flags.REGISTRY, datetime.now(UTC).date()) == []


def test_the_check_names_an_expired_flag_and_its_owner() -> None:
    expired = Flag("forecasting.old", "forecasting", date(2026, 1, 31), "an old switch")

    assert flags.problems((REVIEW, expired), date(2026, 2, 1)) == [
        "forecasting.old: expired on 2026-01-31; forecasting removes or extends it"
    ]
    assert flags.problems((expired,), date(2026, 1, 31)) == []  # the expiry day itself is still valid


def test_flag_keys_are_unique() -> None:
    assert flags.problems((REVIEW, REVIEW), date(2026, 1, 1)) == ["forecasting.review: defined twice"]


@pytest.mark.parametrize(
    ("key", "owner", "description", "on_in"),
    [
        ("Forecasting.review", "forecasting", "x", frozenset()),
        ("forecasting", "forecasting", "x", frozenset()),
        ("forecasting.review", "planning", "x", frozenset()),
        ("forecasting.review", "forecasting", " ", frozenset()),
        ("forecasting.review", "forecasting", "x", frozenset({"moon"})),
    ],
)
def test_a_flag_needs_a_well_formed_key_its_owner_and_a_description(
    key: str, owner: str, description: str, on_in: frozenset[str]
) -> None:
    with pytest.raises(ValueError, match="flag"):
        Flag(key, owner, LATER, description, on_in)


def test_flags_know_every_environment() -> None:
    assert frozenset(get_args(Environment)) == flags.ENVIRONMENTS


def test_an_unknown_flag_is_an_error() -> None:
    assert flags.find((REVIEW,), "forecasting.review") is REVIEW
    with pytest.raises(FlagNotFound):
        flags.find((REVIEW,), "forecasting.reveiw")


def test_a_flag_is_on_by_default_only_in_the_environments_it_names() -> None:
    assert flags.evaluate((REVIEW, OPT_IN), "ci", {}) == {"forecasting.review": True, "planning.scenarios": False}
    assert flags.evaluate((REVIEW,), "production", {}) == {"forecasting.review": False}


def test_a_tenant_choice_counts_only_where_the_flag_allows_one() -> None:
    choices = {"forecasting.review": False, "planning.scenarios": True, "gone.flag": True}

    assert flags.evaluate((REVIEW, OPT_IN), "ci", choices) == {"forecasting.review": True, "planning.scenarios": True}
