"""Simulations of inventory policies (06-inventory-optimization §7, issue #128): the API's side. No numpy: its image
has none."""

from __future__ import annotations

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.pagination import PageParams
from horizon.core.ids import uuid7
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit import api as audit
from horizon.modules.inventory.domain.errors import SimulationNotFound, SimulationRunning
from horizon.modules.inventory.domain.simulations import (
    PolicyChange,
    Scope,
    Simulation,
    SimulationSummary,
    check_changes,
)
from horizon.modules.inventory.infrastructure import simulations_table as table

SIMULATION = "policy_simulation"  # the audit target's type


async def running(unit_of_work: UnitOfWork, context: TenantContext) -> UUID | None:
    async with unit_of_work.transaction(context) as connection:
        return await table.running_simulation(connection)


async def request_simulation_in(
    connection: AsyncConnection,
    context: TenantContext,
    run_id: UUID,
    scope: Scope,
    changes: Sequence[PolicyChange],
    *,
    actor: audit.Actor,
) -> Simulation:
    """Record a simulation for the worker. Raises `InvalidSimulation`, and `SimulationRunning`: one at a time per
    tenant."""
    check_changes(changes)
    await table.lock_simulations(connection, context.tenant_id)
    if await table.running_simulation(connection) is not None:
        raise SimulationRunning("a simulation is running; wait until it ends")
    made = await table.insert_simulation(connection, context.tenant_id, uuid7(), run_id, scope, changes, actor.id)
    await audit.record(
        connection,
        context.tenant_id,
        actor,
        "policy_simulation.requested",
        target=(SIMULATION, made.id),
        details={"run_id": str(run_id), "policies": len(changes)},
    )
    return made


async def get_simulation(unit_of_work: UnitOfWork, context: TenantContext, id_: UUID) -> Simulation:
    async with unit_of_work.transaction(context) as connection:
        found = await table.get_simulation(connection, id_)
    if found is None:
        raise SimulationNotFound("no such simulation")
    return found


async def list_simulations(
    unit_of_work: UnitOfWork, context: TenantContext, page: PageParams
) -> tuple[list[SimulationSummary], str | None]:
    async with unit_of_work.transaction(context) as connection:
        return await table.list_simulations(connection, page)
