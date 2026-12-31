"""When tenant admins are told that the key of their company's directory ends (issue #592). Once it does, nobody who
leaves the company is shut out any more, and nothing fails visibly. Pure: the scheduler's look reads and writes
(`application/key_reminders`)."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from uuid import UUID

REMINDER_KIND = "scim-key-reminder"  # its rows in core.due_work, one per tenant that has made such a key
REMINDER_ITEM = "keys"
SCIM_KEY_ENDING_TOPIC = "identity.scim_key_ending"
DAYS_BEFORE = (30, 7)
AT = time(12, 0)  # UTC: 09:00 in São Paulo
# A newer key replaces an older one once the directory called with it this long after it was made, and after the last
# call with the older one. A single call on the day it was made can be a test at the provider that nobody saved.
MOVED_ON = timedelta(days=1)


@dataclass(frozen=True, slots=True)
class EndingKey:
    """A provisioning key that is not revoked."""

    id: UUID
    created_at: datetime
    expires_at: datetime
    last_used_at: datetime | None
    reminded_days: int | None  # the last of `DAYS_BEFORE` that was told

    @property
    def last_day(self) -> date:
        return (self.expires_at.astimezone(UTC) - timedelta(seconds=1)).date()

    def told_at(self, days: int) -> datetime:
        return datetime.combine(self.last_day - timedelta(days=days), AT, tzinfo=UTC)

    def marks(self) -> list[int]:
        """Of `DAYS_BEFORE`, those that the key lasts longer than: who made a shorter one has just chosen its end."""
        return [days for days in DAYS_BEFORE if self.expires_at - self.created_at > timedelta(days=days)]

    def replaced_by(self, other: EndingKey) -> bool:
        """Whether the directory uses `other`, which ends later, in place of this one. In doubt, it does not."""
        if other.expires_at <= self.expires_at or other.last_used_at is None:
            return False
        since = max(other.created_at, self.last_used_at or other.created_at)
        return other.last_used_at - since >= MOVED_ON


@dataclass(frozen=True, slots=True)
class Look:
    """What a look finds: the last days to tell of now, what each key was told of with that, and when to look again."""

    tell: tuple[date, ...]
    told: Mapping[UUID, int]
    next_at: datetime | None


def look(keys: Collection[EndingKey], now: datetime) -> Look:
    """Tell of each key once at 30 and once at 7 days before its last day. A time that passed untold is told now; when
    both did, once. Two keys that end on one day are told of together."""
    working = [key for key in keys if key.expires_at > now]
    told: dict[UUID, int] = {}
    days_told: set[date] = set()
    later: list[datetime] = []
    for key in working:
        later += [key.told_at(days) for days in key.marks() if key.told_at(days) > now]
        reached = min((days for days in key.marks() if key.told_at(days) <= now), default=None)
        if reached is None or (key.reminded_days is not None and key.reminded_days <= reached):
            continue
        if any(key.replaced_by(other) for other in working):
            later.append(_next_noon(now))  # each day until its end: the directory may go back to it
            continue
        told[key.id] = reached
        days_told.add(key.last_day)
    return Look(tuple(sorted(days_told)), told, min(later, default=None))


def _next_noon(now: datetime) -> datetime:
    noon = datetime.combine(now.astimezone(UTC).date(), AT, tzinfo=UTC)
    return noon if noon > now else noon + timedelta(days=1)
