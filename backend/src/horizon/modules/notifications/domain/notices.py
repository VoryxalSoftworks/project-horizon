"""What a user is told, where, and how often its mail is tried (issues #115, #108, #546, #551, #553, #45,
#592 and #637)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from uuid import UUID


class NoticeKind(StrEnum):
    """What happened. A kind is added with the event it comes from."""

    RUN_COMPLETED = "run_completed"
    RUN_FAILED = "run_failed"
    COMMENT_MENTION = "comment_mention"  # somebody named the user in a comment on a plan
    COMMENT_REPLY = "comment_reply"  # or wrote where the user did, or on an edit of theirs
    SSO_ENDING = "sso_ending"  # a certificate or the client secret of the company's sign-in ends: for tenant admins
    SUPPORT_REQUESTED = "support_requested"  # the Horizon team asks to see the tenant's data: for tenant admins
    SUPPORT_OPENED = "support_opened"  # one of them approved it: for all of them
    DEADLINE_SOON = "deadline_soon"  # a day before: for the owners of an S&OP stage or a demand review, or an assignee
    DEADLINE_PASSED = "deadline_passed"  # and as it passes, while the stage, the review or the task is still open
    URGENT_PURCHASES = "urgent_purchases"  # a calculation has new urgent suggestions: for supply planners
    SCIM_KEY_ENDING = "scim_key_ending"  # the key of the company's directory ends: for tenant admins
    SCHEDULE_MISSED = "schedule_missed"  # a scheduled forecast was given up: for who last saved the schedule


# Kinds that nobody can switch off: an admin who did not see them could not say no to somebody looking at the data.
ALWAYS_TOLD = frozenset({NoticeKind.SUPPORT_REQUESTED, NoticeKind.SUPPORT_OPENED})
OF_A_DAY = frozenset({NoticeKind.SSO_ENDING, NoticeKind.SCIM_KEY_ENDING})  # their scope is the last day (ISO 8601)
SUPPORT_SCOPE = "support"  # their scope: a notice has one, and these are of the whole tenant
PURCHASES_SCOPE = "purchases"  # likewise: a purchase calculation is of the whole tenant


# The outbox topics of the forecasting module, whose `api` needs the `ml` group (a test keeps the names equal).
TOPICS = {
    "forecasting.run_completed": NoticeKind.RUN_COMPLETED,
    "forecasting.run_failed": NoticeKind.RUN_FAILED,
}
MISSED_TOPIC = "forecasting.schedule_missed"  # likewise; it has no run
URGENT_TOPIC = "inventory.urgent_purchases_found"  # the inventory module's, for the same reason
MOST_TOLD = 200  # supply planners told of one calculation: the planners of the scale envelope
RETENTION = timedelta(days=90)  # notices and the log of their deliveries


@dataclass(frozen=True, slots=True)
class Channels:
    """Where a user wants a kind of notice. Everywhere, until they choose."""

    in_app: bool = True
    mail: bool = True


@dataclass(frozen=True, slots=True)
class About:
    """What a notice is of: a forecast run, a comment on a plan version, an access of support, a purchase
    calculation, a forecast schedule, or the deadline of a stage or a task of an S&OP cycle or of the demand review of
    a plan version. Ids only. None: the company's sign-in, or the key of its directory."""

    run_id: UUID | None = None
    plan_version_id: UUID | None = None
    comment_id: UUID | None = None
    sop_cycle_id: UUID | None = None
    sop_stage: str | None = None
    sop_task_id: UUID | None = None
    calculation_id: UUID | None = None
    support: bool = False
    schedule: bool = False

    @property
    def path(self) -> str:
        """Where the web app shows it."""
        if self.run_id is not None:
            return f"/forecast-runs/{self.run_id}"
        if self.calculation_id is not None:
            return "/purchases"
        if self.schedule:  # no run was made
            return "/forecast-runs"
        if self.support:
            return "/admin/support-access"
        if self.comment_id is None and self.plan_version_id is not None:  # a deadline, of a cycle or a demand review
            return f"/plans/{self.plan_version_id}"
        if self.sop_cycle_id is not None:  # that has no plan yet
            return "/plans"
        if self.comment_id is None:
            return "/admin/sso"
        return f"/plans/{self.plan_version_id}?comment={self.comment_id}"


@dataclass(frozen=True, slots=True)
class Notice:
    id: UUID
    kind: NoticeKind
    about: About
    scope: str
    created_at: datetime
    read_at: datetime | None


class DeliveryStatus(StrEnum):
    PENDING = "pending"
    SENT = "sent"  # the mail server took it
    FAILED = "failed"  # refused for good, or every attempt failed
    SKIPPED = "skipped"  # no address to send it to


# How long after each attempt the next one waits: eight attempts, the last about 22 hours after the first.
WAITS = (
    timedelta(minutes=1),
    timedelta(minutes=5),
    timedelta(minutes=15),
    timedelta(hours=1),
    timedelta(hours=3),
    timedelta(hours=6),
    timedelta(hours=12),
)
MAX_ATTEMPTS = len(WAITS) + 1
MAX_AGE = timedelta(days=2)  # after a long outage, older news is not mailed any more; the app still has it


def wait_after(attempt: int) -> timedelta:
    """How long after `attempt` (1 for the first) the delivery is due again. After the last one it is due once more,
    only to be ended if nobody recorded how that attempt went."""
    return WAITS[min(attempt, len(WAITS)) - 1]
