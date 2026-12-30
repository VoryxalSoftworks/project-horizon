"""A tenant's supply network: which location supplies which (issue #127). Read and saved through the API, read by the
purchase calculation. No numpy: the API runs this."""

from __future__ import annotations

from collections.abc import Sequence

from horizon.core.http.pagination import PageParams
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit import api as audit
from horizon.modules.catalog import api as catalog
from horizon.modules.inventory.domain.errors import (
    SupplyNetworkConflict,
    SupplyNetworkNotFound,
    UnknownItemLocations,
)
from horizon.modules.inventory.domain.supply_network import (
    SHOWN_CODES,
    NetworkVersion,
    SuppliedLocation,
    SupplyNetwork,
    check_network,
)
from horizon.modules.inventory.infrastructure import supply_network_table as table

NETWORK = "supply_network"  # the audit target's type


async def get_network(unit_of_work: UnitOfWork, context: TenantContext, version: int | None = None) -> SupplyNetwork:
    """The last version, or this one. Raises `SupplyNetworkNotFound`."""
    async with unit_of_work.transaction(context) as connection:
        found = await table.read_network(connection, version)
    if found is None:
        raise SupplyNetworkNotFound("no such version of the supply network")
    return found


async def list_versions(
    unit_of_work: UnitOfWork, context: TenantContext, page: PageParams
) -> tuple[list[NetworkVersion], str | None]:
    async with unit_of_work.transaction(context) as connection:
        return await table.list_versions(connection, page)


async def save_network(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    locations: Sequence[SuppliedLocation],
    *,
    base_version: int,
    actor: audit.Actor,
) -> SupplyNetwork:
    """Make these locations the next version of the network, for the calculations that start from now on. A network
    equal to the last version keeps that one. Raises `InvalidSupplyNetwork`, `UnknownItemLocations` or, when
    `base_version` is not the last one, `SupplyNetworkConflict`."""
    check_network(locations)
    wanted = tuple(sorted(locations, key=lambda one: one.location_code.encode()))
    codes = [one.location_code for one in wanted]
    missing = await catalog.find_missing_codes(unit_of_work, context, {"location_code": codes})
    if unknown := missing.get("location_code"):
        raise UnknownItemLocations(f"not in master data: location_code: {', '.join(unknown[:SHOWN_CODES])}")
    async with unit_of_work.transaction(context) as connection:
        await table.lock_network(connection, context.tenant_id)
        last = await table.read_network(connection)
        if last is None or last.version != base_version:
            newest = 0 if last is None else last.version
            raise SupplyNetworkConflict(f"the last version is {newest}, not {base_version}: start from it")
        if last.locations == wanted:
            return last
        version = last.version + 1
        await table.insert_network(connection, context.tenant_id, version, wanted, actor.id)
        await audit.record(
            connection,
            context.tenant_id,
            actor,
            "supply_network.changed",
            target=(NETWORK, str(version)),
            details={"version": version, "locations": len(wanted)},
        )
        made = await table.read_network(connection, version)
    if made is None:
        raise RuntimeError("a network that was just saved is gone")
    return made
