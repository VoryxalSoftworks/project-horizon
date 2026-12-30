"""A purchase calculation (06-inventory-optimization §6, issue #46): the worker's side.

It reads the plan's demand, the run's levels and the stock balances from ClickHouse, a block of items at a time, and
adds a proposal for each item-location that needs a purchase now. Nobody sees them before the calculation completes, so
one that stops half-way starts again from nothing.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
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
from horizon.modules.inventory.application.replenishment import Orders, PlanDemand, Policy, Stock, orders
from horizon.modules.inventory.domain.automatic import URGENT_TOPIC
from horizon.modules.inventory.domain.errors import BalancesOld, PlanWithoutLocations
from horizon.modules.inventory.domain.recommendations import CalculationStatus
from horizon.modules.inventory.infrastructure import recommendations_table as table
from horizon.modules.planning import api as planning

CALCULATION = "replenishment_calculation"  # the audit target's type
INSERT_ROWS = 10_000
DELETE_ROWS = 10_000
# Why an item-location has no proposal, besides the run's own reasons (`no_lead_time`, ...).
NO_BALANCE, NOT_SOLD, RECENTLY, ENOUGH = "no_balance", "no_longer_sold", "ordered_recently", "enough_stock"
_KEYS = ["item_code", "location_code"]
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

    await _delete(unit_of_work, context, clean, beat)

    balances = await forecasting.newest_balances(serving, context)
    if balances.old(today):
        raise BalancesOld("the newest stock balances are too old to buy from; send an inventory file")
    if not await forecasting.has_policies(serving, context, calculation.run_id):
        raise forecasting.RunWithoutPolicies("the plan's run has no inventory policies")
    demand = await planning.read_plan_demand(
        unit_of_work, serving, context, calculation.plan_version_id, calculation.edits_seq
    )
    starts, blocks = demand
    terms = await _terms(unit_of_work, context, starts, balances.day, today)
    async with unit_of_work.transaction(context) as connection:
        ordered = await table.ordered(connection, balances.day)
    proposed, skipped = 0, Counter[str]()
    async for block in blocks:
        levels = await forecasting.levels_and_stock(
            serving, context, calculation.run_id, balances.snapshot_id, block.first, block.last
        )
        columns, reasons = await asyncio.to_thread(proposals, block.rows, levels, ordered, terms)
        skipped += reasons
        for start in range(0, len(columns["id"]), INSERT_ROWS):
            part = {name: values[start : start + INSERT_ROWS] for name, values in columns.items()}
            async with unit_of_work.transaction(context) as connection:
                if not await table.still_ours(connection, calculation_id, attempt):
                    return
                await table.insert_proposals(connection, context.tenant_id, calculation_id, part)
            beat()
        proposed += len(columns["id"])
        beat()
    if not await forecasting.balances_are_there(serving, context, balances):
        raise ServingBusy("newer balances replaced these meanwhile; try again")
    done = await _complete(
        unit_of_work,
        context,
        (calculation_id, attempt, calculation.created_by),
        balances,
        proposed,
        skipped,
        since=since,
        today=today,
        actor=actor,
    )
    if done:
        await _delete(unit_of_work, context, lambda c: table.delete_old_proposals(c, DELETE_ROWS), beat)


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
    proposed: int,
    skipped: Counter[str],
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
        dropped = await table.drop_accepted_meanwhile(connection, calculation_id, since)
        if dropped:
            skipped[RECENTLY] += dropped
        done = await table.end_calculation(
            connection,
            calculation_id,
            CalculationStatus.COMPLETED,
            order_date=today,
            balance_snapshot_id=balances.snapshot_id,
            balance_day=balances.day,
            proposed=proposed - dropped,
            skipped=dict(skipped),
        )
        if done:
            await audit.record(
                connection,
                context.tenant_id,
                actor,
                "replenishment_calculation.completed",
                target=(CALCULATION, calculation_id),
                details={"proposed": proposed - dropped},
            )
            logger.info(
                "purchases calculated",
                extra={
                    "calculation_id": str(calculation_id),
                    "proposed": proposed - dropped,
                    "skipped": dict(skipped),
                },
            )
            if urgent:
                payload = {"calculation_id": str(calculation_id), "requested_by": asked_by}
                event_id = uuid.uuid5(_EVENTS, str(calculation_id))
                await write_event(connection, context, event_id, URGENT_TOPIC, payload)
    return done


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
    unit_of_work: UnitOfWork, context: TenantContext, starts: list[date], balance_day: date, today: date
) -> Terms:
    async with unit_of_work.transaction(context) as connection:
        now: datetime = await table.clock(connection)
    known = await catalog.read_item_locations(unit_of_work, context, before=now)
    wanted = known.select([*_KEYS, "minimum_order_quantity", "lot_multiple"])
    some = pc.or_(pc.is_valid(wanted.column("minimum_order_quantity")), pc.is_valid(wanted.column("lot_multiple")))
    ended = await catalog.read_items_no_longer_sold(unit_of_work, context, today)
    days = np.diff(np.array(starts, dtype="datetime64[D]")).astype(np.float64)
    codes = ended.column("item_code").cast(pa.string()).combine_chunks()
    return Terms(starts[0], days, today, balance_day, wanted.filter(some), codes)


def proposals(
    plan: pa.Table, levels: pa.Table, ordered: pa.Table, terms: Terms
) -> tuple[dict[str, list[Any]], Counter[str]]:
    """The columns of the proposals for the item-locations of `levels`, and how many others there are, by reason. An
    item-location is planned with one demand type, the one its levels are of. Raises `PlanWithoutLocations`."""
    levels = _numbered(_text(levels, [*_KEYS, "demand_type", "uncomputed"]), "place")
    if levels.num_rows and pc.any(pc.equal(levels.column("location_code"), pa.scalar(""))).as_py():
        raise PlanWithoutLocations("the plan is not by location, and an order needs one")
    keys = _numbered(_text(plan.select([*_KEYS, "demand_type"]), [*_KEYS, "demand_type"]), "plan_row")
    first, last = _span(levels)
    here = terms.minimums.filter(_between(terms.minimums.column("item_code"), first, last))
    rows = (
        levels.join(keys, [*_KEYS, "demand_type"])
        .join(ordered.filter(_between(ordered.column("item_code"), first, last)), _KEYS)
        .join(_text(here, _KEYS), _KEYS)
        .sort_by("place")
        .combine_chunks()
    )
    if rows.num_rows != levels.num_rows or rows.column("plan_row").null_count:
        raise ProjectionMismatch("ClickHouse holds inventory policies of other series than the plan's")
    if not rows.num_rows:
        return {name: [] for name in ("id",)}, Counter()

    def number(name: str, absent: float = np.nan) -> npt.NDArray[np.float64]:
        found = np.asarray(rows.column(name).cast(pa.float64()).to_numpy(), dtype=np.float64)  # NaN is null
        return np.where(np.isnan(found), absent, found)

    offset = float((terms.today - terms.first).days)
    held = number("held") == 1
    values = plan.column("demand").combine_chunks()
    demand = np.asarray(pc.list_flatten(values).to_numpy(zero_copy_only=False), dtype=np.float64)
    accepted = rows.column("last_accepted").to_numpy().astype("datetime64[D]")
    found = orders(
        PlanDemand(demand.reshape(plan.num_rows, len(terms.days))[number("plan_row").astype(np.int64)], terms.days),
        Stock(
            on_hand=np.where(held, number("on_hand"), np.nan),
            allocated=number("allocated"),
            blocked=number("blocked"),
            in_transit=number("in_transit"),
            on_order=number("on_order"),
            ours_shown=number("shown", 0),
            ours_unshown=number("unshown", 0),
        ),
        Policy(
            lead_time=number("lead_time_days", 0),
            review=number("review_days", 0),
            expected=number("expected_demand"),
            safety_stock=number("safety_stock"),  # NaN: the run has no levels
            minimum=number("minimum_order_quantity"),
            lot=number("lot_multiple"),
            since_order=np.where(
                np.isnat(accepted),
                np.inf,
                (np.datetime64(terms.today) - accepted).astype("timedelta64[D]").astype(float),
            ),
        ),
        balance_day=float((terms.balance_day - terms.first).days),
        today=offset,
    )
    sold = ~np.asarray(pc.is_in(rows.column("item_code"), value_set=terms.ended).to_numpy(), dtype=bool)
    computed = ~np.isnan(number("safety_stock"))
    chosen = np.flatnonzero(sold & computed & held & found.proposed)
    reasons = _reasons(rows, found, sold, computed, held)
    return _columns(rows, found, chosen, terms, offset), reasons


def _reasons(
    rows: pa.Table,
    found: Orders,
    sold: npt.NDArray[np.bool_],
    computed: npt.NDArray[np.bool_],
    held: npt.NDArray[np.bool_],
) -> Counter[str]:
    """How many item-locations have no proposal, by the first reason that applies."""
    counted = Counter({NOT_SOLD: int((~sold).sum())})
    why = rows.column("uncomputed").to_pylist()
    counted.update(why[row] or "no_levels" for row in np.flatnonzero(sold & ~computed))
    planned = sold & computed
    counted[NO_BALANCE] += int((planned & ~held).sum())
    counted[RECENTLY] += int((planned & held & found.recently).sum())
    counted[ENOUGH] += int((planned & held & ~found.recently & ~found.proposed).sum())
    return +counted


def _columns(
    rows: pa.Table, found: Orders, chosen: npt.NDArray[np.int64], terms: Terms, offset: float
) -> dict[str, list[Any]]:
    picked = rows.take(chosen)
    lead = np.asarray(picked.column("lead_time_days").to_numpy(), dtype=np.float64)
    left = np.floor(np.round(found.stockout[chosen] - offset, 6))  # whole days with stock from today on
    below = found.below_reorder_point[chosen]
    quantity = found.quantity[chosen].tolist()
    last = (date.max - terms.today).days
    return {
        "id": [uuid7() for _ in chosen],
        "urgency": (np.where(below, 0, _BELOW) + np.minimum(left, _DAYS)).astype(np.int64).tolist(),
        "item_code": picked.column("item_code").to_pylist(),
        "location_code": picked.column("location_code").to_pylist(),
        "order_date": [terms.today] * len(chosen),
        "lead_time_days": lead.tolist(),
        "review_days": picked.column("review_days").to_pylist(),
        "expected_receipt": [terms.today + timedelta(days=int(days)) for days in np.ceil(lead)],
        "quantity": quantity,
        "suggested_quantity": quantity,
        "need": found.need[chosen].tolist(),
        "minimum_order_quantity": picked.column("minimum_order_quantity").to_pylist(),
        "lot_multiple": picked.column("lot_multiple").to_pylist(),
        "position": found.position[chosen].tolist(),
        "reorder_point": found.reorder_point[chosen].tolist(),
        "order_up_to": found.order_up_to[chosen].tolist(),
        "below_reorder_point": below.tolist(),
        "stockout_on": [terms.today + timedelta(days=int(days)) if days <= last else None for days in left],
    }


def _text(rows: pa.Table, names: list[str]) -> pa.Table:
    """These columns as text, whatever ClickHouse and Arrow made of them, so that tables can be joined."""
    for name in names:
        rows = rows.set_column(rows.column_names.index(name), name, rows.column(name).cast(pa.string()))
    return rows


def _numbered(rows: pa.Table, name: str) -> pa.Table:
    return rows.append_column(name, pa.array(np.arange(rows.num_rows)))


def _span(rows: pa.Table) -> tuple[str, str]:
    items = rows.column("item_code")
    return (items[0].as_py(), items[-1].as_py()) if rows.num_rows else ("", "")


def _between(codes: Any, first: str, last: str) -> Any:  # noqa: ANN401 - Arrow arrays
    return pc.and_(pc.greater_equal(codes, pa.scalar(first)), pc.less_equal(codes, pa.scalar(last)))
