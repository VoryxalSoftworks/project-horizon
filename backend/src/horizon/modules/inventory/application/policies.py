"""A tenant's inventory policies: the lead time, review period and service level of its item-locations, and their
defaults. Read and saved through the API, read by its runs. No `ml`: the API runs this."""

from __future__ import annotations

from collections.abc import Sequence
from uuid import UUID

from horizon.core.data_scope import Dimension
from horizon.core.http.data_scope import OutsideDataScope
from horizon.core.http.pagination import PageParams
from horizon.core.ids import uuid7
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit import api as audit
from horizon.modules.catalog import api as catalog
from horizon.modules.inventory.domain.errors import InvalidInventoryPolicy, UnknownItemLocations
from horizon.modules.inventory.domain.policies import NOTHING, ItemLocationPolicy, PolicyValues
from horizon.modules.inventory.infrastructure import policies_table

SAVE = "inventory_policies"  # the audit target's type: one save
SHOWN_CODES = 10  # unknown codes an answer lists


async def get_defaults(unit_of_work: UnitOfWork, context: TenantContext) -> PolicyValues:
    async with unit_of_work.transaction(context) as connection:
        return await policies_table.read_defaults(connection)


async def save_defaults(
    unit_of_work: UnitOfWork, context: TenantContext, values: PolicyValues, *, actor: audit.Actor
) -> None:
    """Use `values` where an item-location has none, in the runs registered from now on. Raises
    `InvalidInventoryPolicy` for a service level, whose defaults are the segments'."""
    if values.service_level is not None:
        raise InvalidInventoryPolicy("the default service levels are by segment, in the segmentation settings")
    async with unit_of_work.transaction(context) as connection:
        await policies_table.lock_policies(connection, context.tenant_id)
        if await policies_table.read_defaults(connection) == values:
            return
        save_id = uuid7()
        await policies_table.insert_defaults(connection, context.tenant_id, save_id, values)
        await audit.record(
            connection,
            context.tenant_id,
            actor,
            "inventory_policies.changed",
            target=(SAVE, save_id),
            details={"defaults": True},
        )


async def list_policies(
    unit_of_work: UnitOfWork, context: TenantContext, page: PageParams, item_code: str | None = None
) -> tuple[list[ItemLocationPolicy], str | None]:
    """One page of the item-locations with values of their own, by item and location, inside the caller's data scope."""
    async with unit_of_work.transaction(context) as connection:
        return await policies_table.list_policies(connection, page, item_code)


async def save_policies(
    unit_of_work: UnitOfWork, context: TenantContext, policies: Sequence[ItemLocationPolicy], *, actor: audit.Actor
) -> int:
    """Replace what each of these item-locations has of its own, in the runs registered from now on, and return how
    many changed. All or none. Raises `InvalidInventoryPolicy` for one given twice, `UnknownItemLocations`, and
    `OutsideDataScope` when any is outside the caller's."""
    if len({policy.of for policy in policies}) < len(policies):
        raise InvalidInventoryPolicy("an item-location is given twice")
    await _check_known(unit_of_work, context, policies)
    async with unit_of_work.transaction(context) as connection:
        of = {
            Dimension.PRODUCT: {policy.of.item_code for policy in policies},
            Dimension.LOCATION: {policy.of.location_code or "" for policy in policies},
        }
        if not await catalog.all_inside_scope_in(connection, of):
            raise OutsideDataScope("an item-location is outside your data scope")
        await policies_table.lock_policies(connection, context.tenant_id)
        before = await policies_table.read_some(connection, [policy.of for policy in policies])
        changed = [policy for policy in policies if before.get(policy.of, NOTHING) != policy.values]
        if changed:
            save_id: UUID = uuid7()
            await policies_table.insert_policies(connection, context.tenant_id, save_id, changed)
            await audit.record(
                connection,
                context.tenant_id,
                actor,
                "inventory_policies.changed",
                target=(SAVE, save_id),
                details={"item_locations": len(changed)},
            )
    return len(changed)


async def _check_known(
    unit_of_work: UnitOfWork, context: TenantContext, policies: Sequence[ItemLocationPolicy]
) -> None:
    codes = {
        "item_code": sorted({policy.of.item_code for policy in policies}),
        "location_code": sorted({policy.of.location_code for policy in policies if policy.of.location_code}),
    }
    missing = await catalog.find_missing_codes(unit_of_work, context, codes)
    if missing:
        shown = "; ".join(f"{name}: {', '.join(found[:SHOWN_CODES])}" for name, found in sorted(missing.items()))
        raise UnknownItemLocations(f"not in master data: {shown}")
