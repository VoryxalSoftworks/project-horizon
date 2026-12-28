"""When tenant admins are told that a certificate or the client secret of their connection ends (issue #546). Pure: the
scheduler's look reads and writes (`application/sso_reminders`)."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

from horizon.modules.tenancy.domain.sso import Connection, ends_at

REMINDER_KIND = "sso-reminder"  # its rows in core.due_work, one per tenant with a connection
REMINDER_ITEM = "sso"
SSO_ENDING_TOPIC = "tenancy.sso_ending"
DAYS_BEFORE = (30, 7)
AT = time(12, 0)  # UTC: 09:00 in São Paulo


@dataclass(frozen=True, slots=True)
class Look:
    """What a look finds: the last days to tell of now, all that was told so far, and when to look again."""

    tell: tuple[date, ...]
    told: tuple[str, ...]
    next_at: datetime | None


def last_days(connection: Connection) -> list[date]:
    """The last day of each certificate and of the client secret, in order. Two that end together are one."""
    days = {(ends_at(each) - timedelta(seconds=1)).date() for each in connection.settings.certificates}
    if connection.secret_ends_on is not None:
        days.add(connection.secret_ends_on)
    return sorted(days)


def look(connection: Connection, told: Collection[str], now: datetime) -> Look:
    """Tell of each last day once at 30 and once at 7 days before it. A time that passed untold is told now; when both
    did, once; an end that is past is not told, as there is no before any more. A connection that is off reminds nobody,
    and is looked at again when it is switched on."""
    if not connection.enabled:
        return Look((), tuple(sorted(told)), None)
    tell: list[date] = []
    kept: list[str] = []
    later: list[datetime] = []
    for day in last_days(connection):
        reached = [f"{day.isoformat()}:{days}" for days in DAYS_BEFORE if _at(day, days) <= now]
        if day >= now.date() and not set(reached) <= set(told):
            tell.append(day)
        kept += reached
        later += [_at(day, days) for days in DAYS_BEFORE if _at(day, days) > now]
    return Look(tuple(tell), tuple(sorted(kept)), min(later, default=None))


def _at(day: date, days: int) -> datetime:
    return datetime.combine(day - timedelta(days=days), AT, tzinfo=UTC)
