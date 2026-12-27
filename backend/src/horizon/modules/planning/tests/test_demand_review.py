"""The rules of a demand review (05-planning-engine §2.1)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from horizon.modules.planning.domain.demand_review import (
    FURTHEST,
    MAX_OWNERS,
    DemandReview,
    Owner,
    check_deadline,
    check_owners,
)
from horizon.modules.planning.domain.errors import InvalidDemandReview
from horizon.modules.planning.domain.versions import PlanStatus

NOW = datetime(2027, 3, 1, 12, tzinfo=UTC)


def review(*signed: datetime | None) -> DemandReview:
    owners = tuple(Owner(f"u{place}", at) for place, at in enumerate(signed))
    return DemandReview(uuid4(), NOW, 1, "planner", NOW, 0, owners)


def test_a_review_is_complete_when_every_owner_signed() -> None:
    assert review(NOW).complete and review(NOW, NOW).complete
    assert not review(NOW, None).complete


def test_only_a_draft_is_overdue() -> None:
    late = NOW + timedelta(seconds=1)
    assert review(None).overdue(PlanStatus.DRAFT, late)
    assert not review(None).overdue(PlanStatus.DRAFT, NOW)
    assert not review(NOW).overdue(PlanStatus.IN_REVIEW, late)


def test_owners_are_named_once() -> None:
    assert check_owners(["b", "a", "b"]) == ("a", "b")
    for wrong in ([], [str(n) for n in range(MAX_OWNERS + 1)]):
        with pytest.raises(InvalidDemandReview):
            check_owners(wrong)


def test_a_deadline_is_ahead_and_within_a_year() -> None:
    check_deadline(NOW + timedelta(seconds=1), NOW)
    check_deadline(NOW + FURTHEST, NOW)
    for wrong in (NOW, NOW - timedelta(days=1), NOW + FURTHEST + timedelta(seconds=1)):
        with pytest.raises(InvalidDemandReview):
            check_deadline(wrong, NOW)
