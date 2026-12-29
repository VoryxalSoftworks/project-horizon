"""Public interface of the billing module: plans, daily usage records and limits (issues #113 and #319), and monthly
invoices (issue #572).

This is the only file other modules may import (repository-structure §2, enforced by import-linter).

- `set_plan` puts a tenant on a plan (an operator command) and `enroll` makes its daily usage job due.
- `change_plan` is a platform admin's change in the internal admin console (issue #114), which reads the plan with
  `get_subscription` and the usage with `usage_report`.
- The scheduler starts the daily job with `start_due_usage` for each `DAILY_KIND` row of `core.due_work`; the
  worker runs `WORKFLOWS` on `BILLING_TASK_QUEUE` with `worker_activities`, given the active series count and the
  stores whose bytes are counted.
- `check_limit` is the one rule for every meter: soft meters warn at 80 % and 100 %; hard meters warn the same
  way and block only past their limit.
- `set_terms` records what was agreed with a tenant, without which it is never invoiced. The scheduler starts the
  monthly job with `start_due_invoices` for each `INVOICE_KIND` row. For a customer who leaves, `end_billing` records
  the last month, `start_invoices` makes the invoices due, and `invoice_of` reads one.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from horizon.core.clickhouse import Serving
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.billing.application.invoices import end_billing, invoice_of, set_terms
from horizon.modules.billing.application.usage import (
    DailyUsage,
    MeterUsage,
    UsageReport,
    change_plan,
    enroll,
    get_subscription,
    record_daily_usage,
    set_plan,
    usage_report,
)
from horizon.modules.billing.domain.errors import BillingError
from horizon.modules.billing.domain.invoices import INVOICE_KIND, InvoiceStatus
from horizon.modules.billing.domain.prices import PAYMENT_DAYS, InvalidTerms, Terms, centavos, reais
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
    version_of,
)
from horizon.modules.billing.http.router import router
from horizon.modules.billing.infrastructure.invoice_tables import Invoice
from horizon.modules.billing.workflows.activities import CountActiveSeries, UsageActivities
from horizon.modules.billing.workflows.daily_usage import BILLING_TASK_QUEUE, DailyUsageWorkflow
from horizon.modules.billing.workflows.invoice_activities import InvoiceActivities
from horizon.modules.billing.workflows.invoice_starter import start_due_invoices, start_invoices
from horizon.modules.billing.workflows.monthly_invoice import MonthlyInvoiceWorkflow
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
    return (
        activities.record,
        activities.record_seats,
        activities.record_storage,
        activities.expire,
        InvoiceActivities(unit_of_work).make,
    )


WORKFLOWS: Sequence[type] = (DailyUsageWorkflow, MonthlyInvoiceWorkflow)

__all__ = [
    "BILLING_TASK_QUEUE",
    "DAILY_KIND",
    "HARD_METERS",
    "INVOICE_KIND",
    "PAYMENT_DAYS",
    "PLANS",
    "WORKFLOWS",
    "BillingError",
    "CountActiveSeries",
    "DailyUsage",
    "InvalidPlan",
    "InvalidTerms",
    "Invoice",
    "InvoiceStatus",
    "LimitState",
    "Meter",
    "MeterUsage",
    "Plan",
    "Subscription",
    "Terms",
    "UsageReport",
    "UsageWarning",
    "centavos",
    "change_plan",
    "check_limit",
    "end_billing",
    "enroll",
    "get_subscription",
    "invoice_of",
    "reais",
    "record_daily_usage",
    "router",
    "set_plan",
    "set_terms",
    "start_daily_usage",
    "start_due_invoices",
    "start_due_usage",
    "start_invoices",
    "usage_report",
    "version_of",
    "worker_activities",
]
