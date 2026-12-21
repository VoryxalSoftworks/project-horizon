"""When projection retention runs (issue #281, 02-data-platform §4.4): once a week per tenant, Sunday 04:00 UTC,
after the night's runs and the daily usage count (03:00)."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta

RETENTION_KIND = "projection-retention"  # the due row's kind, the workflow's type and the `kind` of its id
RETENTION_ITEM = "all"  # a tenant has one retention row
RETENTION_AT = time(4, 0, tzinfo=UTC)
RETENTION_WEEKDAY = 6  # Sunday
# How long a run that is not published keeps its projections: long enough to notice a failed load (an alert fires
# on it) and re-drive it, short enough that replaced runs do not pile up.
GRACE = timedelta(days=7)


def next_weekly_start(now: datetime) -> datetime:
    """The first Sunday 04:00 UTC after `now`."""
    at = datetime.combine(now.astimezone(UTC).date(), RETENTION_AT)
    at += timedelta(days=(RETENTION_WEEKDAY - at.weekday()) % 7)
    return at if at > now else at + timedelta(days=7)
