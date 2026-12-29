"""The scheduled work of a new tenant, for both that create one: `admin create-tenant` and the provisioner."""

from __future__ import annotations

from datetime import UTC, datetime

from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit import api as audit
from horizon.modules.billing import api as billing
from horizon.modules.forecasting.application.retention import enroll_retention
from horizon.modules.forecasting.application.run_retention import enroll_run_retention
from horizon.modules.planning import api as planning
from horizon.modules.tenancy import api as tenancy


async def enrol_tenant(unit_of_work: UnitOfWork, context: TenantContext) -> None:
    """Make the tenant's usage, retention, audit and comparison of members due, each at its next time. Repeatable."""
    await enrol_retention(unit_of_work, context)
    now = datetime.now(UTC)
    await billing.enroll(unit_of_work, context, now=now)
    await audit.enroll(unit_of_work, context, now=now)
    await tenancy.enroll_members_sync(unit_of_work, context, now=now)


async def enrol_retention(unit_of_work: UnitOfWork, context: TenantContext) -> None:
    """The weekly passes that delete old projections, frozen plans and runs."""
    now = datetime.now(UTC)
    await tenancy.refuse_erased(unit_of_work, context)
    await enroll_retention(unit_of_work, context, now=now)
    await planning.enroll_plan_retention(unit_of_work, context, now=now)
    await enroll_run_retention(unit_of_work, context, now=now)
