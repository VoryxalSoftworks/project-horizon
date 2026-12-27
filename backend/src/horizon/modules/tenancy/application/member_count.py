"""How many of a tenant's members hold a role: for the planner seats that `billing` meters (issue #319)."""

from __future__ import annotations

from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.tenancy.infrastructure import members_table


async def count_active_members(unit_of_work: UnitOfWork, context: TenantContext, roles: frozenset[str]) -> int:
    """The members with at least one of `roles`, each counted once. Someone invited, who has no access before they
    accept, and a disabled member are left out. The list can be behind the identity provider (ADR-0023)."""
    async with unit_of_work.transaction(context) as connection:
        return await members_table.count_active(connection, roles)
