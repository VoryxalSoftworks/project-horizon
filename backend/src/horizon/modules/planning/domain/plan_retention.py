"""When the retention of frozen plans goes over a tenant (issue #463, 02-data-platform §6). How long a plan is kept is
in the database (migration c5a8e1f4d729), where no setting can shorten it."""

from __future__ import annotations

from datetime import time

from horizon.core.recurrence import Recurrence

PLAN_RETENTION_KIND = "plan-retention"  # the due row's kind, the workflow's type and the `kind` of its id
PLAN_RETENTION_ITEM = "all"  # a tenant has one row
PLAN_RETENTION_AT = Recurrence("weekly", time(4, 30), "UTC", weekday=6)  # 30 minutes before the runs' pass
MAX_PLANS = 50  # per pass; the database lets no more go in a week
