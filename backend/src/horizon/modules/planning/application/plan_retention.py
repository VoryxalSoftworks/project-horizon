"""Retention of frozen plans (issue #463, 02-data-platform §6): 2 or 5 years by the tenant's plan, or as its contract
says; then the plan goes, with the pin of its run when no other plan is on it.

The rule is `planning.frozen_plans_past_retention()` in the database, and `planning.expire_frozen_plans` applies it. The
order and the second look are those of the runs (`forecasting.application.run_retention`); a plan has nothing in the
lake, so its edits in ClickHouse are what is left to delete. The run, once no plan pins it, goes in the runs' pass.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from horizon.core.clickhouse import ClickHouse, Credentials
from horizon.core.expired import chunks, delete_rows
from horizon.core.schedules import enrol_due
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.planning.domain.plan_retention import (
    MAX_PLANS,
    PLAN_RETENTION_AT,
    PLAN_RETENTION_ITEM,
    PLAN_RETENTION_KIND,
)
from horizon.modules.planning.infrastructure import expired_plans_table
from horizon.modules.planning.infrastructure.expired_plans_table import PastPlan

TABLES = ("plan_edits", "plan_edits_by_code", "plan_folds", "plan_folds_by_code")
PLANS = "plan_versions"  # the audit target type


@dataclass(frozen=True, slots=True)
class ExpiredPlans:
    plans: int  # deleted by this pass
    waiting: int  # due, for the next one
    pins: int  # runs that no plan holds any more


async def expire_plans(
    unit_of_work: UnitOfWork,
    clickhouse: ClickHouse,
    reader: Credentials,
    retention: Credentials,
    context: TenantContext,
    *,
    clock: datetime,
    actor: Actor,
    max_plans: int = MAX_PLANS,
) -> ExpiredPlans:
    """One pass. `clock` is this process's: the database refuses one that is a day away from its own."""
    tenant, target = context.tenant_id, (PLANS, str(context.tenant_id))
    async with unit_of_work.transaction(context) as connection:
        expired = ExpiredPlans(*await expired_plans_table.expire_plans(connection, max_plans, clock))
        counts: dict[str, str | int | None] = {
            "plans": expired.plans,
            "waiting": expired.waiting,
            "pins": expired.pins,
        }
        await record(connection, tenant, actor, "plan_version.expired", target=target, details=counts)
        left = await expired_plans_table.open_plans(connection)
    for chunk in chunks(left):
        rows = await delete_rows(clickhouse, reader, retention, tenant, TABLES, "plan_version_id", chunk)
        async with unit_of_work.transaction(context) as connection:
            closed = await expired_plans_table.close_plans(connection, [one for one in chunk if one not in rows])
            if rows or closed:
                counts = {"plans": len(rows), "clickhouse_rows": sum(rows.values()), "closed": closed}
                await record(connection, tenant, actor, "plan_version.purged", target=target, details=counts)
    return expired


async def preview_plans(unit_of_work: UnitOfWork, context: TenantContext) -> list[PastPlan]:
    """The frozen plans past their period, by the rule the pass applies, with what holds each. Deletes nothing."""
    async with unit_of_work.transaction(context) as connection:
        return await expired_plans_table.plans_past_retention(connection)


async def enroll_plan_retention(unit_of_work: UnitOfWork, context: TenantContext, *, now: datetime) -> datetime:
    """Make the tenant's weekly pass due at its next start, and return when. Safe to repeat."""
    due = PLAN_RETENTION_AT.next_after(now)
    async with unit_of_work.transaction(context) as connection:
        await enrol_due(connection, context.tenant_id, PLAN_RETENTION_KIND, PLAN_RETENTION_ITEM, due)
    return due
