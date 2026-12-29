"""The monthly invoice workflow (issue #572): invoice the tenant's finished months that have no invoice.

The scheduler (ADR-0020) starts it on the 1st at 09:00 UTC from the tenant's `monthly-invoice` row of `core.due_work`,
which only a tenant with billing terms has. `admin invoice-final` starts it too, for a customer who leaves. It runs on
the `horizon-billing` task queue.

Like `daily_usage`, this module imports nothing heavy: the activity is named here and defined in `invoice_activities`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from temporalio import workflow

with workflow.unsafe.imports_passed_through():
    from horizon.core.workflows.conventions import RETRY_POLICY, TenantScoped

MONTHLY_KIND = "monthly-invoice"  # the workflow's type and the `kind` of its id
MAKE = "billing.invoices.make"
MAKE_ATTEMPT = timedelta(minutes=5)  # 24 months at most, a few short queries each
MAKE_WINDOW = timedelta(hours=2)
INVOICE_BUDGET = MAKE_WINDOW + timedelta(minutes=20)  # the grant's TTL


@dataclass(frozen=True, kw_only=True)
class InvoiceInput(TenantScoped):
    pass


@workflow.defn(name=MONTHLY_KIND)
class MonthlyInvoiceWorkflow:
    @workflow.run
    async def run(self, arg: InvoiceInput) -> list[int]:
        """How many months were issued, and how many are held."""
        made: list[int] = await workflow.execute_activity(
            MAKE,
            arg,
            result_type=list[int],
            start_to_close_timeout=MAKE_ATTEMPT,
            schedule_to_close_timeout=MAKE_WINDOW,
            retry_policy=RETRY_POLICY,
        )
        return made
