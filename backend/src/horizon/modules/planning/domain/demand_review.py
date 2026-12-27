"""The demand review of a plan version (05-planning-engine §2.1): who has to sign it off, until when, and who did.

Each owner signs off the plan as an event of its log of edits (`seq`) left it. A sign-off counts while that is the
newest event and the owners are those of its round: whoever signed has seen the numbers that go to review."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from horizon.modules.planning.domain.errors import InvalidDemandReview
from horizon.modules.planning.domain.versions import PlanStatus

MAX_OWNERS = 10
FURTHEST = timedelta(days=366)  # a deadline is within a year: later is a mistake


@dataclass(frozen=True, slots=True)
class Owner:
    user_id: str
    signed_at: datetime | None  # when they gave the sign-off that counts, if they have


@dataclass(frozen=True, slots=True)
class DemandReview:
    plan_version_id: UUID
    due_at: datetime
    round: int  # grows when the owners change and when the plan goes back to draft: nothing signed before counts
    set_by: str
    set_at: datetime
    seq: int  # the newest event of the log of edits: what a sign-off is of
    owners: tuple[Owner, ...]

    @property
    def complete(self) -> bool:
        return all(owner.signed_at is not None for owner in self.owners)

    def owner(self, user_id: str) -> Owner | None:
        return next((owner for owner in self.owners if owner.user_id == user_id), None)

    def overdue(self, status: PlanStatus, now: datetime) -> bool:
        """Whether its plan should be in review by now, and is a draft."""
        return status is PlanStatus.DRAFT and now > self.due_at


def check_owners(user_ids: Sequence[str]) -> tuple[str, ...]:
    """Each one once, in one order. Raises InvalidDemandReview."""
    owners = tuple(sorted(set(user_ids)))
    if not 1 <= len(owners) <= MAX_OWNERS:
        raise InvalidDemandReview(f"a demand review has 1 to {MAX_OWNERS} owners")
    return owners


def check_deadline(due_at: datetime, now: datetime) -> None:
    """Raises InvalidDemandReview."""
    if not now < due_at <= now + FURTHEST:
        raise InvalidDemandReview("the deadline of a demand review is in the future, within a year")
