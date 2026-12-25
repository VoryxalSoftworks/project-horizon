"""When the retention of forecast runs goes over a tenant (issue #463, 02-data-platform §6). How long a run is kept is
in the database (migration c5a8e1f4d729), where no setting can shorten it."""

from __future__ import annotations

from datetime import time

from horizon.core.recurrence import Recurrence

RUN_RETENTION_KIND = "run-retention"  # the due row's kind, the workflow's type and the `kind` of its id
RUN_RETENTION_ITEM = "all"  # a tenant has one row
# After the plans' pass (04:30), so that a run goes the same night as the last plan built on it.
RUN_RETENTION_AT = Recurrence("weekly", time(5, 0), "UTC", weekday=6)
MAX_RUNS = 500  # per pass; the database lets no more go in a week
