"""Public interface of the billing module: plans, daily usage records and limits (issues #113 and #319).

This is the only file other modules may import (repository-structure §2, enforced by import-linter).

- `set_plan` puts a tenant on a plan (an operator command) and `enroll` makes its daily usage job due.
- The scheduler starts the daily job with `start_due_usage` for each `DAILY_KIND` row of `core.due_work`; the
  worker runs `WORKFLOWS` on `BILLING_TASK_QUEUE` with `worker_activities`, given the active series count and the
  stores whose bytes are counted.
- `check_limit` is the one rule for every meter: soft meters warn at 80 % and 100 %; hard meters warn the same
  way and block only past their limit.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from horizon.core.clickhouse import Serving
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.billing.application.usage import (
    DailyUsage,
    MeterUsage,
    UsageReport,
    enroll,
    record_daily_usage,
    set_plan,
    usage_report,
)
from horizon.modules.billing.domain.errors import BillingError
from horizon.modules.billing.domain.usage import (
    DAILY_KIND,
    HARD_METERS,
    PLANS,
    InvalidPlan,
    LimitState,
    Meter,
    Plan,
    Subscription,
    UsageWarning,
    check_limit,
)
from horizon.modules.billing.http.router import router
from horizon.modules.billing.workflows.activities import CountActiveSeries, UsageActivities
from horizon.modules.billing.workflows.daily_usage import BILLING_TASK_QUEUE, DailyUsageWorkflow
from horizon.modules.billing.workflows.starter import start_daily_usage, start_due_usage


def worker_activities(
    unit_of_work: UnitOfWork,
    active_series: CountActiveSeries | None,
    *,
    lake: ObjectStorage | None = None,
    serving: Serving | None = None,
) -> Sequence[Callable[..., Any]]:
    """The activities of `BILLING_TASK_QUEUE`. Without an active series count, or without both stores of the storage
    count, those meters fail each day and the others are recorded."""
    activities = UsageActivities(unit_of_work, active_series, lake, serving)
    return (activities.record, activities.record_seats, activities.record_storage, activities.expire)


WORKFLOWS: Sequence[type] = (DailyUsageWorkflow,)

__all__ = [
    "BILLING_TASK_QUEUE",
    "DAILY_KIND",
    "HARD_METERS",
    "PLANS",
    "WORKFLOWS",
    "BillingError",
    "CountActiveSeries",
    "DailyUsage",
    "InvalidPlan",
    "LimitState",
    "Meter",
    "MeterUsage",
    "Plan",
    "Subscription",
    "UsageReport",
    "UsageWarning",
    "check_limit",
    "enroll",
    "record_daily_usage",
    "router",
    "set_plan",
    "start_daily_usage",
    "start_due_usage",
    "usage_report",
    "worker_activities",
]
