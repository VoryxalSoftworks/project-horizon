"""A purchase calculation (06-inventory-optimization §6, issues #46, #127 and #576): the worker's side.

It reads the plan's demand, the run's levels and the stock balances from ClickHouse, a block of items at a time, and
adds a proposal for each item-location that needs a purchase now, or a transfer where the tenant's supply network says
which location supplies it. Transfers that a limit touches wait for the last block. Nobody sees the proposals before
the calculation completes, so one that stops half-way starts again from nothing.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Any
from uuid import UUID

import numpy as np
import numpy.typing as npt
import pyarrow as pa
import pyarrow.compute as pc
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.clickhouse import Serving
from horizon.core.clickhouse_loads import ProjectionMismatch
from horizon.core.http.errors import ServingBusy
from horizon.core.ids import uuid7
from horizon.core.outbox import write_event
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit import api as audit
from horizon.modules.catalog import api as catalog
from horizon.modules.forecasting import api as forecasting
from horizon.modules.inventory.application import network as networks
from horizon.modules.inventory.application.blocks import KEYS, as_text, between, number, numbered
from horizon.modules.inventory.application.distribution import Centres, Supply, Tree, supply
from horizon.modules.inventory.application.replenishment import Orders, PlanDemand, Policy, Stock, orders
from horizon.modules.inventory.domain.automatic import URGENT_TOPIC
from horizon.modules.inventory.domain.errors import BalancesOld, PlanWithoutLocations
from horizon.modules.inventory.domain.recommendations import CalculationStatus, Kind, LimitedBy
from horizon.modules.inventory.infrastructure import recommendations_table as table
from horizon.modules.planning import api as planning

CALCULATION = "replenishment_calculation"  # the audit target's type
INSERT_ROWS = 10_000
DELETE_ROWS = 10_000
# Why an item-location has no proposal, besides the run's own reasons (`no_lead_time`, ...).
NO_BALANCE, NOT_SOLD, RECENTLY, ENOUGH = "no_balance", "no_longer_sold", "ordered_recently", "enough_stock"
# And in a supply network.
CYCLE, OUTSIDE = "supply_cycle", "source_not_in_network"
SOURCE_NO_BALANCE, SOURCE_OUT = "source_no_balance", "source_out_of_stock"
_EVENTS = uuid.UUID("0f6a3c1d-52b8-4e07-9d4a-7b1e5c8f2a63")  # namespace of the ids of the calculations' events
_BELOW, _DAYS = 1_000_000, 999_999  # of `urgency`
logger = logging.getLogger("horizon.inventory")


@dataclass(frozen=True, slots=True)
class Terms:
    """What is the same for every item-location."""

    first: date  # of the plan's periods
    days: npt.NDArray[np.float64]  # the length of each
    today: date
    balance_day: date
    minimums: pa.Table  # item_code, location_code, minimum_order_quantity, lot_multiple
    ended: pa.Array[Any]  # the items no longer sold
    promised: pa.Table | None = None  # item_code, location_code, promised: what left and its balance does not show
    network: networks.Network | None = None


@dataclass(frozen=True, slots=True)
class Block:
    """What a block of items gives."""

    proposals: pa.Table
    waiting: pa.Table  # transfers that a limit touches
    skipped: Counter[str]


async def calculate(
    unit_of_work: UnitOfWork,
    serving: Serving,
    context: TenantContext,
    calculation_id: UUID,
    *,
    today: date,
    actor: audit.Actor,
    beat: Callable[[], None] = lambda: None,
) -> None:
    """Work the calculation out and complete it; nothing when it has ended, or once another attempt took it over: a
    worker that lost touch with Temporal may still write, and its rows would double those of the next.

    Raises `NoInventoryBalances`, `BalancesOld`, `PlanWithoutLocations` or `RunWithoutPolicies`, which asking again
    does not change, and `ServingBusy`."""
    attempt = uuid7()
    async with unit_of_work.transaction(context) as connection:
        since = await table.lock_recommendations(connection, context.tenant_id)  # what is accepted by now is counted
        if not await table.claim_calculation(connection, calculation_id, attempt):
            return
        calculation = await table.get_calculation(connection, calculation_id)
    if calculation is None:
        raise RuntimeError("a calculation that was claimed is gone")

    async def clean(connection: AsyncConnection) -> int:
        if not await table.still_ours(connection, calculation_id, attempt):
            return 0
        return await table.delete_proposals_of(connection, calculation_id, DELETE_ROWS)

    async def clean_unconverted(connection: AsyncConnection) -> int:
        if not await table.still_ours(connection, calculation_id, attempt):
            return 0
        return await table.delete_unconverted_of(connection, calculation_id, DELETE_ROWS)

    await _delete(unit_of_work, context, clean, beat)
    await _delete(unit_of_work, context, clean_unconverted, beat)

    balances = await forecasting.newest_balances(serving, context)
    if balances.old(today):
        raise BalancesOld("the newest stock balances are too old to buy from; send an inventory file")
    if not await forecasting.has_policies(serving, context, calculation.run_id):
        raise forecasting.RunWithoutPolicies("the plan's run has no inventory policies")
    demand = await planning.read_plan_demand(
        unit_of_work, serving, context, calculation.plan_version_id, calculation.edits_seq
    )
    starts, blocks = demand
    async with unit_of_work.transaction(context) as connection:
        now: datetime = await table.clock(connection)
    known = await catalog.read_item_locations(unit_of_work, context, before=now)
    terms = await _terms(unit_of_work, context, known, starts, balances.day, today)
    async with unit_of_work.transaction(context) as connection:
        ordered = await table.ordered(connection, balances.day)
        promised = await table.promised(connection, balances.day)
        version, network = await networks.read_network(connection, context, known, today=today, since=since, before=now)
    terms = replace(terms, promised=promised, network=network)
    del known

    proposed, skipped, waiting = Counter[str](), Counter[str](), list[pa.Table]()

    async def add(rows: pa.Table) -> bool:
        """Whether the calculation is still this attempt's."""
        for start in range(0, rows.num_rows, INSERT_ROWS):
            part = await asyncio.to_thread(_values, rows.slice(start, INSERT_ROWS))
            async with unit_of_work.transaction(context) as connection:
                if not await table.still_ours(connection, calculation_id, attempt):
                    return False
                await table.insert_proposals(connection, context.tenant_id, calculation_id, part)
            beat()
        proposed.update(_kinds(rows))
        return True

    async for block in blocks:
        levels = await forecasting.levels_and_stock(
            serving, context, calculation.run_id, balances.snapshot_id, block.first, block.last
        )
        outside = None
        if network is not None:
            outside = await forecasting.balances_outside_run(
                serving, context, calculation.run_id, balances.snapshot_id, block.first, block.last
            )
        found = await asyncio.to_thread(proposals, block.rows, levels, ordered, terms, outside)
        skipped += found.skipped
        if found.waiting.num_rows:
            waiting.append(found.waiting)
        if not await add(found.proposals):
            return
        beat()
    held: pa.Array[Any] = pa.array([], pa.string())  # the items of the transfers that a limit touches
    if network is not None:
        unconverted = network.unconverted
        if waiting:
            found_limited = await asyncio.to_thread(networks.under_limits, network, pa.concat_tables(waiting))
            waiting.clear()
            skipped += found_limited.skipped
            held = pc.unique(found_limited.transfers.column("item_code").combine_chunks())
            unconverted = networks.distinct([unconverted, found_limited.unconverted])
            if not await add(found_limited.transfers):
                return
        for start in range(0, unconverted.num_rows, INSERT_ROWS):
            async with unit_of_work.transaction(context) as connection:
                if not await table.still_ours(connection, calculation_id, attempt):
                    return
                await _name(connection, context, calculation_id, unconverted.slice(start, INSERT_ROWS))
            beat()
    if not await forecasting.balances_are_there(serving, context, balances):
        raise ServingBusy("newer balances replaced these meanwhile; try again")
    done = await _complete(
        unit_of_work,
        context,
        (calculation_id, attempt, calculation.created_by),
        balances,
        Found(proposed, skipped, version, network, held),
        since=since,
        today=today,
        actor=actor,
    )
    if done:
        await _delete(unit_of_work, context, lambda c: table.delete_old_proposals(c, DELETE_ROWS), beat)
        await _delete(unit_of_work, context, lambda c: table.delete_old_unconverted(c, DELETE_ROWS), beat)


@dataclass(frozen=True, slots=True)
class Found:
    """What a calculation says of itself when it completes."""

    proposed: Counter[str]  # by kind
    skipped: Counter[str]
    network_version: int | None
    network: networks.Network | None
    held: pa.Array[Any]  # the items of the transfers that a limit touches


async def fail(
    unit_of_work: UnitOfWork, context: TenantContext, calculation_id: UUID, error_code: str, *, actor: audit.Actor
) -> None:
    """End a calculation that cannot complete. Its rows go with the next one that does."""
    async with unit_of_work.transaction(context) as connection:
        if await table.end_calculation(connection, calculation_id, CalculationStatus.FAILED, error_code=error_code):
            await audit.record(
                connection,
                context.tenant_id,
                actor,
                "replenishment_calculation.failed",
                target=(CALCULATION, calculation_id),
                details={"error_code": error_code},
            )


async def _complete(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    claimed: tuple[UUID, UUID, str],  # the calculation, the attempt, and who asked for it
    balances: forecasting.Balances,
    found: Found,
    *,
    since: datetime,
    today: date,
    actor: audit.Actor,
) -> bool:
    calculation_id, attempt, asked_by = claimed
    # Before the lock, which every decision waits for: this takes seconds with 1,000,000 proposals. The calculation
    # before stays the same, since one runs at a time. A proposal that `drop_accepted_meanwhile` takes out below still
    # counts here, so a notice may come of a purchase that somebody has just accepted.
    async with unit_of_work.transaction(context) as connection:
        urgent = await table.has_new_urgent(connection, calculation_id)
    async with unit_of_work.transaction(context) as connection:
        await table.lock_recommendations(connection, context.tenant_id)
        if not await table.still_ours(connection, calculation_id, attempt):
            return False
        if await table.reopened_since(connection, since):
            raise ServingBusy("an accepted purchase was taken back meanwhile; calculate again")
        proposed, skipped = found.proposed.copy(), found.skipped.copy()
        dropped = {RECENTLY: await table.drop_accepted_meanwhile(connection, calculation_id, since)}
        if found.network_version is not None:
            dropped[SOURCE_OUT] = await table.drop_promised_meanwhile(connection, calculation_id, since)
        if found.network is not None and found.network.rooms:
            dropped |= await _drop_over_limits(connection, context, calculation_id, found.network, found.held, since)
        for reason, gone in dropped.items():
            proposed.subtract(gone)
            skipped[reason] += gone.total()
        purchases, transfers = proposed[Kind.PURCHASE], proposed[Kind.TRANSFER]
        skipped = +skipped
        done = await table.end_calculation(
            connection,
            calculation_id,
            CalculationStatus.COMPLETED,
            order_date=today,
            balance_snapshot_id=balances.snapshot_id,
            balance_day=balances.day,
            proposed=purchases,
            transfers=transfers,
            network_version=found.network_version,
            skipped=dict(skipped),
        )
        if done:
            details: dict[str, str | int | None] = {"proposed": purchases}
            if found.network_version is not None:
                details |= {"transfers": transfers, "network_version": found.network_version}
            await audit.record(
                connection,
                context.tenant_id,
                actor,
                "replenishment_calculation.completed",
                target=(CALCULATION, calculation_id),
                details=details,
            )
            logger.info(
                "purchases calculated",
                extra={"calculation_id": str(calculation_id), **details, "skipped": dict(skipped)},
            )
            if urgent:
                payload = {"calculation_id": str(calculation_id), "requested_by": asked_by}
                event_id = uuid.uuid5(_EVENTS, str(calculation_id))
                await write_event(connection, context, event_id, URGENT_TOPIC, payload)
    return done


async def _drop_over_limits(
    connection: AsyncConnection,
    context: TenantContext,
    calculation_id: UUID,
    network: networks.Network,
    held: pa.Array[Any],
    since: datetime,
) -> dict[str, Counter[Kind]]:
    """Take back what does not fit under a limit any more, for what was accepted since `since`."""
    accepted = await table.sent(connection, network.by_item, since=since)
    if not accepted.num_rows:
        return {}
    rooms, unconverted = networks.less_accepted(network, accepted)
    await _name(connection, context, calculation_id, unconverted)
    factors = network.units.of(held).to_pydict()
    closed = [(room.source, room.location, None, -1.0) for room in rooms if room.quantity is None]  # not even zero fits
    left = [(room.source, room.location, room.unit, room.quantity) for room in rooms if room.quantity is not None]
    return {
        networks.NOT_COUNTABLE: await table.drop_over_limits(connection, calculation_id, closed, factors),
        networks.OVER_CAPACITY: await table.drop_over_limits(connection, calculation_id, left, factors),
    }


async def _name(
    connection: AsyncConnection, context: TenantContext, calculation_id: UUID, unconverted: pa.Table
) -> None:
    """Keep these items and units with the calculation, and the item's own unit beside them."""
    for start in range(0, unconverted.num_rows, INSERT_ROWS):
        await _name_some(connection, context, calculation_id, unconverted.slice(start, INSERT_ROWS))


async def _name_some(
    connection: AsyncConnection, context: TenantContext, calculation_id: UUID, unconverted: pa.Table
) -> None:
    items, units = ([str(one) for one in unconverted.column(name).to_pylist()] for name in networks.UNCONVERTED.names)
    own = await catalog.read_item_units_in(connection, sorted(set(items)))
    rows = [(item, unit, own.get(item)) for item, unit in zip(items, units, strict=True)]
    await table.insert_unconverted(connection, context.tenant_id, calculation_id, rows)


async def _delete(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    some: Callable[[AsyncConnection], Awaitable[int]],
    beat: Callable[[], None],
) -> None:
    while True:
        async with unit_of_work.transaction(context) as connection:
            deleted = await some(connection)
        beat()
        if deleted < DELETE_ROWS:
            return


async def _terms(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    known: pa.Table,
    starts: list[date],
    balance_day: date,
    today: date,
) -> Terms:
    wanted = known.select([*KEYS, "minimum_order_quantity", "lot_multiple"])
    some = pc.or_(pc.is_valid(wanted.column("minimum_order_quantity")), pc.is_valid(wanted.column("lot_multiple")))
    ended = await catalog.read_items_no_longer_sold(unit_of_work, context, today)
    days = np.diff(np.array(starts, dtype="datetime64[D]")).astype(np.float64)
    codes = ended.column("item_code").cast(pa.string()).combine_chunks()
    return Terms(starts[0], days, today, balance_day, wanted.filter(some), codes)


def proposals(
    plan: pa.Table, levels: pa.Table, ordered: pa.Table, terms: Terms, outside: pa.Table | None = None
) -> Block:
    """The proposals for the item-locations of `levels`, and for the centres of a network that supply them, whose
    balances are in `outside`; and how many others there are, by reason. An item-location is planned with one demand
    type, the one its levels are of. Raises `PlanWithoutLocations`."""
    levels = as_text(levels, [*KEYS, "demand_type", "uncomputed"])
    if not levels.num_rows:
        return Block(_NOTHING, _NOTHING, Counter())
    if pc.any(pc.equal(levels.column("location_code"), pa.scalar(""))).as_py():
        raise PlanWithoutLocations("the plan is not by location, and an order needs one")
    of_the_run = levels.num_rows
    placed: tuple[Tree, npt.NDArray[np.bool_]] | None = None
    if terms.network is not None and outside is not None:
        levels, tree, sells = networks.placed(terms.network, levels, outside)
        placed = tree, sells
    rows = _joined(plan, levels, ordered, terms)
    if pc.any(pc.is_null(rows.column("plan_row").slice(0, of_the_run))).as_py():
        raise ProjectionMismatch("ClickHouse holds inventory policies of other series than the plan's")

    values = plan.column("demand").combine_chunks()
    cells = np.asarray(pc.list_flatten(values).to_numpy(zero_copy_only=False), dtype=np.float64)
    planned = cells.reshape(plan.num_rows, len(terms.days))
    demand = np.zeros((rows.num_rows, len(terms.days)))
    demand[:of_the_run] = planned[number(rows, "plan_row", 0)[:of_the_run].astype(np.int64)]
    held = number(rows, "held") == 1
    accepted = rows.column("last_accepted").to_numpy().astype("datetime64[D]")
    since_order = (np.datetime64(terms.today) - accepted).astype("timedelta64[D]").astype(float)
    promised = np.zeros(rows.num_rows) if terms.promised is None else number(rows, "promised", 0)
    left = 0 if placed is not None else promised  # of a network that was taken away since: `supply` takes it off itself
    stock = Stock(
        on_hand=np.where(held, number(rows, "on_hand") - left, np.nan),
        allocated=number(rows, "allocated"),
        blocked=number(rows, "blocked"),
        in_transit=number(rows, "in_transit"),
        on_order=number(rows, "on_order"),
        ours_shown=number(rows, "shown", 0),
        ours_unshown=number(rows, "unshown", 0),
    )
    policy = Policy(
        lead_time=number(rows, "lead_time_days", 0),
        review=number(rows, "review_days", 0),
        expected=number(rows, "expected_demand"),
        safety_stock=number(rows, "safety_stock"),  # NaN: the run has no levels
        minimum=number(rows, "minimum_order_quantity"),
        lot=number(rows, "lot_multiple"),
        since_order=np.where(np.isnat(accepted), np.inf, since_order),
    )
    days = {
        "balance_day": float((terms.balance_day - terms.first).days),
        "today": float((terms.today - terms.first).days),
    }
    sold = ~np.asarray(pc.is_in(rows.column("item_code"), value_set=terms.ended).to_numpy(), dtype=bool)
    if placed is None or terms.network is None:
        found = orders(PlanDemand(demand, terms.days), stock, policy, **days)
        computed = ~np.isnan(policy.safety_stock)
        chosen = np.flatnonzero(sold & computed & held & found.proposed)
        why = _reasons(rows, sold, computed, held, found.recently, found.proposed)
        return Block(_columns(rows, found, chosen, terms, days["today"]), _NOTHING, why)

    tree, sells = placed
    # A centre whose demand is what it sends has none of its own, nor levels of it. Its times are the run's.
    ships = ~sells & (np.arange(rows.num_rows) < of_the_run)
    demand[ships] = 0
    timed = ~np.isnan(number(rows, "lead_time_days"))
    policy.expected[ships] = 0
    policy.safety_stock[ships] = np.where(timed, 0.0, np.nan)[ships]
    if ships.any():
        reasons = rows.column("uncomputed").to_pylist()
        for row in np.flatnonzero(ships).tolist():
            reasons[row] = None if timed[row] else networks.NO_LEAD_TIME
        rows = _with_reasons(rows, reasons)
    centres = Centres(promised, sells)
    supplied = supply(PlanDemand(demand, terms.days), stock, policy, tree, centres, **days)
    return _in_network(rows, supplied, tree, policy, sold, held, terms, days["today"])


def _with_reasons(rows: pa.Table, reasons: list[Any]) -> pa.Table:
    return rows.set_column(rows.column_names.index("uncomputed"), "uncomputed", pa.array(reasons, pa.string()))


def _joined(plan: pa.Table, levels: pa.Table, ordered: pa.Table, terms: Terms) -> pa.Table:
    """The rows of `levels`, in their order, with their row of the plan, what was ordered and promised, and their
    minimum and lots."""
    keys = numbered(as_text(plan.select([*KEYS, "demand_type"]), [*KEYS, "demand_type"]), "plan_row")
    levels = numbered(levels, "place")
    first, last = pc.min(levels.column("item_code")).as_py(), pc.max(levels.column("item_code")).as_py()
    rows = levels.join(keys, [*KEYS, "demand_type"])
    others = [ordered, as_text(terms.minimums, KEYS)]
    if terms.promised is not None:
        others.append(terms.promised)
    for other in others:
        rows = rows.join(other.filter(between(other.column("item_code"), first, last)), KEYS)
    if rows.num_rows != levels.num_rows:
        raise ProjectionMismatch("an item-location of the plan is there twice")
    return rows.sort_by("place").combine_chunks()


def _in_network(
    rows: pa.Table,
    found: Supply,
    tree: Tree,
    policy: Policy,
    sold: npt.NDArray[np.bool_],
    held: npt.NDArray[np.bool_],
    terms: Terms,
    offset: float,
) -> Block:
    moved = tree.parent >= 0
    names = rows.column("uncomputed").to_pylist()
    for row in np.flatnonzero(tree.level < 0):
        names[row] = CYCLE
    for row in np.flatnonzero(tree.outside):
        names[row] = OUTSIDE
    rows = _with_reasons(rows, names)
    computed = ~np.isnan(policy.safety_stock) & (tree.level >= 0) & ~tree.outside
    asked = found.requested > 0
    gets = found.quantity > 0
    chosen = np.flatnonzero(sold & gets)
    why = _reasons(rows, sold, computed, held, found.recently, asked)
    none = sold & asked & ~gets
    why[SOURCE_NO_BALANCE] += int((none & ~found.source_held).sum())
    why[SOURCE_OUT] += int((none & found.source_held).sum())

    columns = _columns(rows, found, chosen, terms, offset)
    transfer = moved[chosen]
    above: Any = pa.array(np.where(moved, tree.parent, 0)[chosen], mask=~transfer)
    cut = found.quantity[chosen] < found.requested[chosen]
    for name, values in (
        ("kind", np.where(transfer, Kind.TRANSFER.value, Kind.PURCHASE.value).tolist()),
        ("source_location_code", rows.column("location_code").combine_chunks().take(above)),
        ("requested_quantity", pa.array(found.requested[chosen], mask=~transfer)),
        ("limited_by", [LimitedBy.SOURCE_STOCK.value if one else None for one in (transfer & cut).tolist()]),
    ):
        columns = columns.set_column(
            columns.column_names.index(name), PROPOSAL.field(name), pa.array(values, PROPOSAL.field(name).type)
        )
    if terms.network is None or not terms.network.rooms:
        return Block(columns, _NOTHING, +why)
    waits = pa.array(transfer & networks.limited(terms.network, columns))
    return Block(columns.filter(pc.invert(waits)), columns.filter(waits), +why)


def _reasons(
    rows: pa.Table,
    sold: npt.NDArray[np.bool_],
    computed: npt.NDArray[np.bool_],
    held: npt.NDArray[np.bool_],
    recently: npt.NDArray[np.bool_],
    asked: npt.NDArray[np.bool_],
) -> Counter[str]:
    """How many item-locations have no proposal, by the first reason that applies."""
    counted = Counter({NOT_SOLD: int((~sold).sum())})
    why = rows.column("uncomputed").to_pylist()
    counted.update(why[row] or "no_levels" for row in np.flatnonzero(sold & ~computed))
    planned = sold & computed
    counted[NO_BALANCE] += int((planned & ~held).sum())
    counted[RECENTLY] += int((planned & held & recently).sum())
    counted[ENOUGH] += int((planned & held & ~recently & ~asked).sum())
    return +counted


_PROPOSAL: list[pa.Field[pa.DataType]] = [  # as `inventory.recommendations`, but for its id
    pa.field("kind", pa.string()),
    pa.field("urgency", pa.int64()),
    pa.field("item_code", pa.string()),
    pa.field("location_code", pa.string()),
    pa.field("source_location_code", pa.string()),
    pa.field("order_date", pa.date32()),
    pa.field("lead_time_days", pa.float64()),
    pa.field("review_days", pa.float64()),
    pa.field("expected_receipt", pa.date32()),
    pa.field("quantity", pa.float64()),
    pa.field("suggested_quantity", pa.float64()),
    pa.field("requested_quantity", pa.float64()),
    pa.field("limited_by", pa.string()),
    pa.field("need", pa.float64()),
    pa.field("minimum_order_quantity", pa.float64()),
    pa.field("lot_multiple", pa.float64()),
    pa.field("position", pa.float64()),
    pa.field("reorder_point", pa.float64()),
    pa.field("order_up_to", pa.float64()),
    pa.field("below_reorder_point", pa.bool_()),
    pa.field("stockout_on", pa.date32()),
]
PROPOSAL = pa.schema(_PROPOSAL)
_NOTHING = PROPOSAL.empty_table()


def _columns(
    rows: pa.Table, found: Orders | Supply, chosen: npt.NDArray[np.int64], terms: Terms, offset: float
) -> pa.Table:
    """The proposals of these rows, as purchases."""
    count = len(chosen)
    picked = rows.take(chosen)
    lead = np.asarray(picked.column("lead_time_days").to_numpy(), dtype=np.float64)
    left = np.floor(np.round(found.stockout[chosen] - offset, 6))  # whole days with stock from today on
    below = found.below_reorder_point[chosen]
    today, last = np.datetime64(terms.today), (date.max - terms.today).days
    ends = left <= last
    quantity = pa.array(found.quantity[chosen])
    made = {
        "kind": pa.array([Kind.PURCHASE.value] * count, pa.string()),
        "urgency": pa.array((np.where(below, 0, _BELOW) + np.minimum(left, _DAYS)).astype(np.int64)),
        "order_date": pa.array([terms.today] * count, pa.date32()),
        "expected_receipt": pa.array(today + np.ceil(lead).astype("timedelta64[D]")),
        "quantity": quantity,
        "suggested_quantity": quantity,
        "need": pa.array(found.need[chosen]),
        "position": pa.array(found.position[chosen]),
        "reorder_point": pa.array(found.reorder_point[chosen]),
        "order_up_to": pa.array(found.order_up_to[chosen]),
        "below_reorder_point": pa.array(below),
        "stockout_on": pa.array(today + np.where(ends, left, 0).astype("timedelta64[D]"), mask=~ends),
        **{name: pa.nulls(count) for name in ("source_location_code", "requested_quantity", "limited_by")},
    }
    return pa.table(
        [
            (made[field.name] if field.name in made else picked.column(field.name)).cast(field.type)
            for field in PROPOSAL
        ],
        schema=PROPOSAL,
    )


def _values(rows: pa.Table) -> dict[str, list[Any]]:
    return {"id": [uuid7() for _ in range(rows.num_rows)], **rows.to_pydict()}


def _kinds(rows: pa.Table) -> Counter[str]:
    transfers = rows.filter(pc.equal(rows.column("kind"), pa.scalar(Kind.TRANSFER.value))).num_rows
    return Counter({Kind.PURCHASE.value: rows.num_rows - transfers, Kind.TRANSFER.value: transfers})
