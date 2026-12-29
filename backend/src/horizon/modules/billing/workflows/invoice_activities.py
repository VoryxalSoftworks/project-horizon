"""The activity that makes a tenant's invoices, on the worker's `horizon-billing` queue."""

from __future__ import annotations

from datetime import UTC, datetime

from temporalio import activity
from temporalio.exceptions import ApplicationError

from horizon.core.auditing import audited
from horizon.core.tenancy import current_tenant
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor
from horizon.modules.billing.application.invoices import make_invoices
from horizon.modules.billing.workflows.monthly_invoice import MAKE, InvoiceInput


class InvoiceActivities:
    def __init__(self, unit_of_work: UnitOfWork) -> None:
        self._unit_of_work = unit_of_work

    @activity.defn(name=MAKE)
    @audited("invoice.issued", "invoice.held")
    async def make(self, arg: InvoiceInput) -> list[int]:
        """Invoice the tenant's months that may be. A repeat makes no second invoice of a month."""
        del arg  # the tenant is the grant's
        context = current_tenant()  # bound by the worker's interceptor from the verified grant
        if context is None:
            raise ApplicationError(
                "no tenant context: activities run behind TenantGrantInterceptor", non_retryable=True
            )
        actor = Actor.system(activity.info().workflow_id or "unknown")
        made = await make_invoices(self._unit_of_work, context, clock=datetime.now(UTC), actor=actor)
        return [made.issued, made.held]
