"""Enrolling a tenant in the daily seal and check of its audit log (08 §10, ADR-0020)."""

from __future__ import annotations

from datetime import datetime

from horizon.core.schedules import enrol_due
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.domain.schedule import AUDIT_ITEM, AUDIT_KIND, next_daily_audit


async def enroll(unit_of_work: UnitOfWork, context: TenantContext, *, now: datetime) -> datetime:
    """Make the tenant's daily audit run due at its next start, and return when. Safe to repeat."""
    due = next_daily_audit(now)
    async with unit_of_work.transaction(context) as connection:
        await enrol_due(connection, context.tenant_id, AUDIT_KIND, AUDIT_ITEM, due)
    return due
