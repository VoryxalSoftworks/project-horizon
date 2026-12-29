"""Feature flag definitions, and who decides a flag for a tenant (issues #80 and #549)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import get_args

import pytest

from horizon.core.cache import JITTER
from horizon.core.settings import Environment, Settings
from horizon.modules.tenancy.application import flags as service
from horizon.modules.tenancy.domain import flags
from horizon.modules.tenancy.domain.errors import FlagNotFound
from horizon.modules.tenancy.domain.flags import DecidedBy, Decision, Flag, PlatformDecision, Said, decide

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
    assert flags.evaluate((REVIEW, OPT_IN), "ci", Said()) == {"forecasting.review": True, "planning.scenarios": False}
    assert flags.evaluate((REVIEW,), "production", Said()) == {"forecasting.review": False}


def test_a_tenant_choice_counts_only_where_the_flag_allows_one() -> None:
    said = Said(tenant={"forecasting.review": False, "planning.scenarios": True, "gone.flag": True})

    assert flags.evaluate((REVIEW, OPT_IN), "ci", said) == {"forecasting.review": True, "planning.scenarios": True}


@pytest.mark.parametrize("default", [True, False])
@pytest.mark.parametrize("tenant", [True, False, None])
@pytest.mark.parametrize("platform", [True, False, None])
@pytest.mark.parametrize("may_choose", [True, False])
def test_the_platform_wins_over_the_tenant_and_the_tenant_over_the_environment(
    default: bool, tenant: bool | None, platform: bool | None, may_choose: bool
) -> None:
    on_in = frozenset({"production"}) if default else frozenset()
    flag = Flag("planning.scenarios", "planning", LATER, "scenarios", on_in, tenant_choice=may_choose)
    said = Said(
        tenant={} if tenant is None else {flag.key: tenant},
        platform={} if platform is None else {flag.key: platform},
    )

    decision = decide(flag, "production", said)

    if platform is not None:
        assert decision == Decision(platform, DecidedBy.PLATFORM)
    elif may_choose and tenant is not None:
        assert decision == Decision(tenant, DecidedBy.TENANT)
    else:
        assert decision == Decision(default, DecidedBy.ENVIRONMENT)


def test_a_decision_of_a_flag_that_is_gone_is_ignored() -> None:
    assert flags.evaluate((REVIEW,), "ci", Said(platform={"gone.flag": True})) == {"forecasting.review": True}


def test_a_decision_given_back_is_another_version_than_none() -> None:
    assert (PlatformDecision().tag, PlatformDecision(None, 2).tag) == ("none", "2")


def test_a_cached_answer_and_a_slow_read_fit_in_60_seconds() -> None:
    """The console cannot drop the API's cached answer. The oldest one was read just before the change, by a statement
    that took its whole time limit, and then kept as long as the jitter allows."""
    slowest_read = Settings.model_fields["pg_statement_timeout_ms"].default / 1000
    longest_kept = service.SAID.ttl * (1 + JITTER)

    assert slowest_read + longest_kept < service.FOLLOWED_WITHIN == 60
