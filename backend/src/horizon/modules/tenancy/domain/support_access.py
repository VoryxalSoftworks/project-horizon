"""An access of the Horizon team to a tenant's data, which a tenant admin approves (issue #551, ADR-0034).

What is here says how an access looks. What holds it is in the database (migration 20261229_1900_support_access): its
roles, the trigger that writes every time, and the views that answer only while an access is open."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from uuid import UUID

SUPPORT_KIND = "support-access"  # of core.due_work: when an access, or the wait for its answer, is over
REQUESTED_TOPIC = "tenancy.support_requested"
OPENED_TOPIC = "tenancy.support_opened"
MIN_REASON, MAX_REASON = 10, 500  # characters
MAX_HOURS = 4
MAX_READS = 1000  # of one access


class SupportAccessState(StrEnum):
    WAITING = "waiting"  # for a tenant admin's answer
    OPEN = "open"
    DECLINED = "declined"
    WITHDRAWN = "withdrawn"  # by who asked, before an answer
    UNANSWERED = "unanswered"  # for 72 hours
    ENDED = "ended"


class EndedBy(StrEnum):
    TIME = "time"
    TENANT = "tenant"
    PLATFORM = "platform"


@dataclass(frozen=True, slots=True, kw_only=True)
class SupportAccess:
    id: UUID
    requested_by: str  # the platform admin's id in their own realm
    reason: str
    hours: int
    requested_at: datetime
    answer_by: datetime
    approved: bool | None  # None: not answered
    answered_at: datetime | None
    ends_at: datetime | None  # of an approved one
    ended_by_platform: bool
    lapsed: bool
    ended_at: datetime | None  # None also for one whose time is over and whose end nobody has written yet
    reads: int
    seen_at: datetime  # the database's clock at the read: what `state` goes by
    answered_by: str | None = None  # a user of the tenant: only the tenant is told
    ended_by_user: str | None = None  # the same

    @property
    def state(self) -> SupportAccessState:
        if self.approved is False:
            return SupportAccessState.DECLINED
        if self.approved:
            assert self.ends_at is not None
            open_still = self.ended_at is None and self.seen_at < self.ends_at
            return SupportAccessState.OPEN if open_still else SupportAccessState.ENDED
        if self.ended_by_platform:
            return SupportAccessState.WITHDRAWN
        if self.ended_at is not None or self.seen_at >= self.answer_by:
            return SupportAccessState.UNANSWERED
        return SupportAccessState.WAITING

    @property
    def over_at(self) -> datetime | None:
        """When it ended, also before anybody wrote it down; None while it waits or is open."""
        if self.state in (SupportAccessState.WAITING, SupportAccessState.OPEN):
            return None
        return self.ended_at or self.ends_at or self.answer_by

    @property
    def ended_by(self) -> EndedBy | None:
        """Who ended an access that was open."""
        if self.state is not SupportAccessState.ENDED:
            return None
        if self.ended_by_platform:
            return EndedBy.PLATFORM
        # Ended before its time and not by the platform: by a tenant admin. The console may not read by which.
        return EndedBy.TIME if self.lapsed or self.ended_at is None else EndedBy.TENANT
