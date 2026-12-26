"""Holding a tenant's forecast runs and plans against retention (issue #463, 02-data-platform §6), for a lawsuit or a
contract. While a hold stands, the database deletes none of them; nothing else about the tenant changes."""

from __future__ import annotations

from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.tenancy.domain.closing import valid_reference
from horizon.modules.tenancy.domain.errors import TenantNotFound
from horizon.modules.tenancy.infrastructure.retention_holds_table import delete_hold, insert_hold
from horizon.modules.tenancy.infrastructure.tenants_table import select_tenant


async def hold_retention(unit_of_work: UnitOfWork, context: TenantContext, reference: str, *, actor: Actor) -> bool:
    """Whether this made the hold: a tenant has one at most. `reference` is the id of the request, no names. Raises
    InvalidReference or TenantNotFound."""
    valid_reference(reference)
    async with unit_of_work.transaction(context) as connection:
        if await select_tenant(connection, context.tenant_id) is None:
            raise TenantNotFound("no such tenant")
        made = await insert_hold(connection, context.tenant_id, reference)
        if made:
            await record(
                connection,
                context.tenant_id,
                actor,
                "tenant.retention_held",
                target=("tenant", context.tenant_id),
                details={"reference": reference},
            )
    return made


async def release_retention(unit_of_work: UnitOfWork, context: TenantContext, *, actor: Actor) -> bool:
    """End the hold, and say whether there was one."""
    async with unit_of_work.transaction(context) as connection:
        reference = await delete_hold(connection)
        if reference is not None:
            await record(
                connection,
                context.tenant_id,
                actor,
                "tenant.retention_released",
                target=("tenant", context.tenant_id),
                details={"reference": reference},
            )
    return reference is not None
