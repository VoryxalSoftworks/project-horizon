"""When a tenant's daily audit run is due (08 §10; issue #213): once a day, a little after the grace a closed day
waits before it is sealed (`application.integrity.SEAL_GRACE`), so a worker whose clock is some minutes behind still
finds yesterday closed."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta

AUDIT_KIND = "daily-audit"  # the due work's kind and the kind of the workflow's id
AUDIT_ITEM = "days"  # the one item of the kind per tenant
DAILY_AT = time(1, 15)  # UTC
CHECKED_DAYS = 35  # what the daily check compares again: more than a month, so a monthly job's change is seen

RETENTION_YEARS = 5  # of a month of the log, from its end (02-data-platform §6); the database's functions say the same

# From its seal, by the audit bucket's lifecycle (infra/lake/retention.json): a year more than the log keeps the day.
DIGEST_LIFE = timedelta(days=2192)


def kept_from(now: datetime) -> date:
    """The first day whose month ended less than `RETENTION_YEARS` ago: the log must still have it and all after it."""
    today = now.astimezone(UTC).date()
    return date(today.year - RETENTION_YEARS, today.month, 1)


def next_daily_audit(after: datetime) -> datetime:
    """The first daily run strictly after `after`. Missed days need no run of their own: a run seals every closed
    day that has no digest yet."""
    candidate = datetime.combine(after.astimezone(UTC).date(), DAILY_AT, tzinfo=UTC)
    return candidate if candidate > after else candidate + timedelta(days=1)
