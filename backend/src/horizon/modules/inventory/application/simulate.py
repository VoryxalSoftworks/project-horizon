"""A simulation of inventory policies (06-inventory-optimization §7, issue #128): the worker's side.

All that it reads stays as it was when the simulation was asked for: the run and its demand never change, and master
data is read as of then. So an attempt that stops half-way starts again and finds the same.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, fields, replace
from uuid import UUID

import numpy as np
import numpy.typing as npt
import pyarrow as pa
import pyarrow.compute as pc

from horizon.core.ids import uuid7
from horizon.core.lake import InvalidLakePath
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.ml.panel import Panel
from horizon.ml.policy_replay import METHOD, Outcome, Supply, excluded, replay
from horizon.ml.safety_stock import Terms
from horizon.ml.segmentation import by_item_location
from horizon.modules.audit import api as audit
from horizon.modules.catalog import api as catalog
from horizon.modules.forecasting import api as forecasting
from horizon.modules.inventory.application.levels import read_run_policies
from horizon.modules.inventory.application.replenishment import rounded_up
from horizon.modules.inventory.application.simulations import SIMULATION
from horizon.modules.inventory.domain.errors import SimulationTooLarge
from horizon.modules.inventory.domain.segmentation import SEGMENTS
from horizon.modules.inventory.domain.simulations import (
    CURRENT,
    MAX_ITEM_LOCATIONS,
    GroupResult,
    PolicyChange,
    PolicyResult,
    Scope,
)
from horizon.modules.inventory.infrastructure import simulations_table as table

BLOCK = 5_000  # item-locations replayed at a time, which bounds memory
_KEYS = ("item_code", "location_code")
_ROW = "__row"
logger = logging.getLogger("horizon.inventory")

type Floats = npt.NDArray[np.float64]


@dataclass(frozen=True, slots=True)
class Portfolio:
    """The item-locations of a simulation, a row each."""

    policies: pa.Table  # of the run (`POLICIES_SCHEMA`), in the scope
    panel: Panel  # as recorded
    demand: Floats  # with the estimated demand of stockouts
    supply: Supply
    cost: Floats  # NaN: master data has none


async def simulate(
    unit_of_work: UnitOfWork,
    storage: ObjectStorage,
    context: TenantContext,
    simulation_id: UUID,
    *,
    actor: audit.Actor,
    limit: int = MAX_ITEM_LOCATIONS,
) -> None:
    """Work the simulation out and complete it; nothing when it has ended, or once another attempt took it over.

    Raises `RunNotFound`, `RunNotCompleted`, `RunWithoutPolicies` or `SimulationTooLarge`, which asking again does not
    change."""
    attempt = uuid7()
    async with unit_of_work.transaction(context) as connection:
        if not await table.claim_simulation(connection, simulation_id, attempt):
            return
        simulation = await table.get_simulation(connection, simulation_id)
    if simulation is None:
        raise RuntimeError("a simulation that was claimed is gone")
    try:
        policies = await read_run_policies(storage, context, simulation.run_id)
    except InvalidLakePath:
        await forecasting.get_run(unit_of_work, context, simulation.run_id)  # retention may have deleted it
        raise forecasting.RunWithoutPolicies("the run has no inventory policies") from None
    policies = in_scope(policies, simulation.scope)
    if policies.num_rows > limit:
        raise SimulationTooLarge(f"{policies.num_rows} item-locations; a simulation takes up to {limit}")

    recorded = await forecasting.run_demand(
        unit_of_work, storage, context, simulation.run_id, lambda series: _among(series, policies)
    )
    locations = await catalog.read_item_locations(unit_of_work, context, before=simulation.created_at)
    costs = await catalog.read_unit_costs(unit_of_work, context, before=simulation.created_at)
    portfolio = await asyncio.to_thread(_portfolio, policies, recorded, locations, costs)
    terms = [terms_of(policies, None), *(terms_of(policies, change) for change in simulation.changes)]
    reasons = await asyncio.to_thread(excluded, portfolio.panel, portfolio.demand, terms)
    rows = np.flatnonzero(np.array([reason is None for reason in reasons], dtype=bool))
    parts: list[list[Outcome]] = []
    for start in range(0, len(rows), BLOCK):  # a block is a thread of its own, so a cancellation waits for one only
        parts.append(await asyncio.to_thread(_replay, portfolio, terms, rows[start : start + BLOCK]))
    outcomes = [_joined([part[number] for part in parts]) for number in range(len(terms))]
    segments = np.array(policies.column("segment").to_pylist(), dtype=object)[rows]
    names = [CURRENT, *(change.name for change in simulation.changes)]
    groups = grouped(names, outcomes, segments, portfolio.cost[rows])
    skipped = dict(Counter(reason for reason in reasons if reason is not None))

    async with unit_of_work.transaction(context) as connection:
        done = await table.complete_simulation(
            connection, simulation_id, attempt, method=METHOD, skipped=skipped, groups=groups
        )
        if done:
            await audit.record(
                connection,
                context.tenant_id,
                actor,
                "policy_simulation.completed",
                target=(SIMULATION, simulation_id),
                details={"item_locations": len(rows)},
            )
    if done:
        logger.info(
            "policies simulated",
            extra={"simulation_id": str(simulation_id), "item_locations": len(rows), "skipped": skipped},
        )


async def fail(
    unit_of_work: UnitOfWork, context: TenantContext, simulation_id: UUID, error_code: str, *, actor: audit.Actor
) -> None:
    """End a simulation that cannot complete."""
    async with unit_of_work.transaction(context) as connection:
        if await table.fail_simulation(connection, simulation_id, error_code):
            await audit.record(
                connection,
                context.tenant_id,
                actor,
                "policy_simulation.failed",
                target=(SIMULATION, simulation_id),
                details={"error_code": error_code},
            )


def in_scope(policies: pa.Table, scope: Scope) -> pa.Table:
    """The rows of a run's policies that fit all that the scope says."""
    if scope.segments:
        policies = policies.filter(pc.is_in(policies.column("segment"), value_set=pa.array(scope.segments)))
    for name in _KEYS:
        code = getattr(scope, name)
        if code is not None:
            policies = policies.filter(pc.equal(policies.column(name), pa.scalar(code)))  # a null is left out
    return policies.combine_chunks()


def terms_of(policies: pa.Table, change: PolicyChange | None) -> Terms:
    """What each item-location is planned with: the run's own, with what `change` changes."""

    def number(name: str) -> Floats:
        return np.asarray(policies.column(name).cast(pa.float64()).to_numpy(), dtype=np.float64).copy()  # NaN is null

    found = Terms(
        number("lead_time_days"),
        number("lead_time_deviation_days"),
        number("review_days"),
        number("service_level"),
    )
    if change is None:
        return found
    segments = np.array(policies.column("segment").to_pylist(), dtype=object)
    for segment, level in change.service_levels.items():
        found.service_level[segments == segment] = level
    for values, days in (
        (found.lead_time, change.lead_time_days),
        (found.lead_time_deviation, change.lead_time_deviation_days),
        (found.review, change.review_days),
    ):
        if days is not None:
            values[:] = days
    return found


def grouped(
    names: Sequence[str], outcomes: Sequence[Outcome], segments: npt.NDArray[np.object_], cost: Floats
) -> list[GroupResult]:
    """The policies side by side: of all the item-locations, then of each segment that has any."""
    there = [segment for segment in SEGMENTS if (segments == segment).any()]
    everyone = np.ones(len(segments), dtype=bool)
    found = []
    for segment, rows in [(None, everyone), *((segment, segments == segment) for segment in there)]:
        priced = rows & np.isfinite(cost)
        found.append(
            GroupResult(
                segment=segment,
                item_locations=int(rows.sum()),
                unpriced=int(rows.sum() - priced.sum()),
                policies=tuple(
                    _result(name, outcome, rows, priced, cost) for name, outcome in zip(names, outcomes, strict=True)
                ),
            )
        )
    return found


def _result(
    name: str, outcome: Outcome, rows: npt.NDArray[np.bool_], priced: npt.NDArray[np.bool_], cost: Floats
) -> PolicyResult:
    average = outcome.stock / np.maximum(outcome.days, 1)
    demand, late = (float((values[priced] * cost[priced]).sum()) for values in (outcome.demand, outcome.late))
    cycles, served = float(outcome.cycles[rows].sum()), float(outcome.served_cycles[rows].sum())
    return PolicyResult(
        name=name,
        cycle_service_level=served / cycles if cycles else None,
        fill_rate=1 - late / demand if demand else None,
        average_inventory_value=float((average[priced] * cost[priced]).sum()) if priced.any() else None,
        average_inventory_quantity=float(average[rows][0]) if rows.sum() == 1 else None,
        orders=int(outcome.orders[rows].sum()),
        stockout_days=int(outcome.waiting_days[rows].sum()),
    )


def _replay(portfolio: Portfolio, terms: Sequence[Terms], rows: npt.NDArray[np.int64]) -> list[Outcome]:
    whole = portfolio.panel
    panel = Panel(whole.series.take(rows), whole.bucket, whole.periods, whole.quantity[rows], whole.state[rows])
    policies = [Terms(*(getattr(one, name)[rows] for name in Terms.__slots__)) for one in terms]
    supply = Supply(*(getattr(portfolio.supply, name)[rows] for name in Supply.__slots__))
    return replay(panel, portfolio.demand[rows], policies, supply, rounded_up)


def _joined(parts: Sequence[Outcome]) -> Outcome:
    empty = np.empty(0)
    return Outcome(
        **{
            field.name: np.concatenate([getattr(part, field.name) for part in parts]) if parts else empty
            for field in fields(Outcome)
        }
    )


def _among(series: pa.Table, policies: pa.Table) -> npt.NDArray[np.bool_]:
    """Which series are of an item-location of `policies`."""
    keys = [key for key in _KEYS if key in series.column_names]
    numbered = series.select(keys).append_column(_ROW, pa.array(np.arange(series.num_rows)))
    kept = numbered.join(policies.select(keys), keys=keys, join_type="left semi")
    found = np.zeros(series.num_rows, dtype=bool)
    found[kept.column(_ROW).to_numpy()] = True
    return found


def _portfolio(policies: pa.Table, recorded: forecasting.RunDemand, locations: pa.Table, costs: pa.Table) -> Portfolio:
    """Everything by item-location, in the order of `policies`. Raises `RunInputsChanged` when the run's demand is not
    of the same ones."""
    panel, _ = by_item_location(recorded.panel)
    estimated, _ = by_item_location(replace(recorded.panel, quantity=recorded.estimated))
    keys = [key for key in _KEYS if key in panel.series.column_names]
    numbered = panel.series.select(keys).append_column("__series", pa.array(np.arange(panel.series.num_rows)))
    here = policies.select(keys).append_column(_ROW, pa.array(np.arange(policies.num_rows)))
    found = here.join(numbered, keys=keys, join_type="left outer").sort_by(_ROW)
    place = found.column("__series")
    if found.num_rows != policies.num_rows or place.null_count:
        raise forecasting.RunInputsChanged("the run's inventory policies are of other item-locations")
    order = place.to_numpy().astype(np.int64)
    ordered = Panel(panel.series.take(order), panel.bucket, panel.periods, panel.quantity[order], panel.state[order])
    both = policies.select(_KEYS).append_column(_ROW, pa.array(np.arange(policies.num_rows)))
    limits = locations.select([*_KEYS, "minimum_order_quantity", "lot_multiple"])
    limited = both.join(limits, keys=list(_KEYS), join_type="left outer").sort_by(_ROW)
    priced = both.join(costs, keys="item_code", join_type="left outer").sort_by(_ROW)

    def number(rows: pa.Table, name: str) -> Floats:
        return np.asarray(rows.column(name).cast(pa.float64()).to_numpy(), dtype=np.float64)  # NaN is null

    supply = Supply(number(limited, "minimum_order_quantity"), number(limited, "lot_multiple"), _drawn_by(policies))
    return Portfolio(policies, ordered, estimated.quantity[order], supply, number(priced, "unit_cost"))


def _drawn_by(policies: pa.Table) -> npt.NDArray[np.uint64]:
    """A number for each item-location that depends on its codes only."""
    codes = zip(*(policies.column(key).to_pylist() for key in _KEYS), strict=True)
    digests = b"".join(
        hashlib.blake2b(f"{item}\0{location or ''}".encode(), digest_size=8).digest() for item, location in codes
    )
    return np.frombuffer(digests, dtype="<u8").astype(np.uint64)
