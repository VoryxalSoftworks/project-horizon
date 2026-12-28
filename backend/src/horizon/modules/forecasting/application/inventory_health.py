"""The inventory health of a run (issue #489, 06-inventory-optimization §9): the state of each item-location, from the
run's policies and the newest stock balances. Like the forecast review, it reads PostgreSQL and ClickHouse only."""

from __future__ import annotations

import math
from uuid import UUID

from horizon.core.clickhouse import Serving
from horizon.core.http.errors import InvalidCursor, ServingBusy
from horizon.core.http.pagination import KeyValue, PageParams, decode_cursor, encode_cursor, query_digest
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.forecasting.application.review import projected_run
from horizon.modules.forecasting.domain.inventory_health import (
    Balances,
    HealthFilter,
    HealthGroup,
    HealthGroupKey,
    ItemLocationHealth,
    NoInventoryBalances,
)
from horizon.modules.forecasting.domain.ranges import UnknownGrouping
from horizon.modules.forecasting.domain.run_policies import RunWithoutPolicies
from horizon.modules.forecasting.infrastructure import health_reads, serving_reads
from horizon.modules.forecasting.infrastructure.health_reads import After
from horizon.modules.ingestion import api as ingestion

_GONE = "the balances of this list are gone; read it again from the start"


async def read_groups(
    unit_of_work: UnitOfWork,
    serving: Serving,
    context: TenantContext,
    run_id: UUID,
    by: HealthGroupKey,
    only: HealthFilter,
    page: PageParams,
) -> tuple[Balances, HealthGroup, list[HealthGroup], str | None]:
    """The balances used, the total, and one page of the groups with the next page's cursor. The cursor holds the
    snapshot, so that newer balances do not mix into later pages."""
    key = query_digest("inventory-health", str(run_id), by.value, *_filter_parts(only))
    after, snapshot_id = None, None
    if page.cursor is not None:
        found, flagged, code = decode_cursor(page.cursor, key, [UUID, int, str])
        snapshot_id, after = UUID(str(found)), (int(str(flagged)), str(code))
        if not 0 <= after[0] < 2**64:  # a count is a UInt64
            raise InvalidCursor("the cursor is not valid for this list")
    locations = await _has_locations(unit_of_work, serving, context, run_id, only, by)
    balances = await _balances(serving, context, snapshot_id)
    total, groups = await health_reads.groups(
        serving, context, run_id, balances.snapshot_id, by, only, after, page.limit + 1, locations=locations
    )
    await _still_listed(serving, context, balances, first=page.cursor is None)
    if len(groups) <= page.limit:
        return balances, total, groups, None
    groups = groups[: page.limit]
    last = groups[-1]
    return balances, total, groups, encode_cursor(key, [balances.snapshot_id, last.flagged, last.code or ""])


async def list_item_locations(
    unit_of_work: UnitOfWork,
    serving: Serving,
    context: TenantContext,
    run_id: UUID,
    only: HealthFilter,
    page: PageParams,
) -> tuple[Balances, list[ItemLocationHealth], str | None]:
    """The balances used and one page of the item-locations, the worst first."""
    key = query_digest("inventory-health-item-locations", str(run_id), *_filter_parts(only))
    after, snapshot_id = None, None
    if page.cursor is not None:
        found, rank, off, item, location, demand_type = decode_cursor(page.cursor, key, [UUID, int, str, str, str, str])
        snapshot_id, after = (
            UUID(str(found)),
            _after(int(str(rank)), str(off), str(item), str(location), str(demand_type)),
        )
    locations = await _has_locations(unit_of_work, serving, context, run_id, only)
    balances = await _balances(serving, context, snapshot_id)
    rows = await health_reads.item_locations(
        serving, context, run_id, balances.snapshot_id, only, after, page.limit + 1, locations=locations
    )
    await _still_listed(serving, context, balances, first=page.cursor is None)
    listed = [row for row, _ in rows[: page.limit]]
    if len(rows) <= page.limit:
        return balances, listed, None
    last = rows[page.limit - 1][1]
    place: list[KeyValue] = [last.rank, last.off, last.item_code, last.location_code, last.demand_type]
    return balances, listed, encode_cursor(key, [balances.snapshot_id, *place])


def _after(rank: int, off: str, item: str, location: str, demand_type: str) -> After:
    try:
        known = 0 <= rank < 2**8 and not math.isnan(float(off))
    except ValueError:
        known = False
    if not known:
        raise InvalidCursor("the cursor is not valid for this list")
    return After(rank, off, item, location, demand_type)


def _filter_parts(only: HealthFilter) -> list[str]:
    state = "" if only.state is None else only.state.value
    return [only.segment or "", only.location_code or "", only.item_code or "", state]


async def _has_locations(
    unit_of_work: UnitOfWork,
    serving: Serving,
    context: TenantContext,
    run_id: UUID,
    only: HealthFilter,
    by: HealthGroupKey | None = None,
) -> bool:
    """Whether the run's item-locations have locations. Raises `UnknownGrouping` when they are asked for and it has
    none, and `RunWithoutPolicies` for a run without levels to compare with."""
    run = await projected_run(unit_of_work, context, run_id)
    snapshot = await ingestion.get_snapshot(unit_of_work, context, run.snapshot_id)
    locations = "location_code" in snapshot.grain.keys
    if not locations and (by is HealthGroupKey.LOCATION or only.location_code is not None):
        raise UnknownGrouping("the run's item-locations have no location")
    if not await serving_reads.has_policies(serving, context, run_id):
        raise RunWithoutPolicies(
            "the run has no inventory policies: it was made or loaded before runs had them, or they were pruned"
        )
    return locations


async def newest_balances(serving: Serving, context: TenantContext) -> Balances:
    """The balances that everything is compared with now. Raises `NoInventoryBalances`."""
    return await _balances(serving, context, None)


async def balances_are_there(serving: Serving, context: TenantContext, balances: Balances) -> bool:
    """Whether they still are, asked after reading them: retention unlists a snapshot before it deletes its rows."""
    return await health_reads.balances(serving, context, balances.snapshot_id) is not None


async def _still_listed(serving: Serving, context: TenantContext, balances: Balances, *, first: bool) -> None:
    """Checked again after a read: retention unlists a snapshot before it deletes rows, so these were all there."""
    if await health_reads.balances(serving, context, balances.snapshot_id) is None:
        raise ServingBusy("newer balances replaced these meanwhile; try again") if first else InvalidCursor(_GONE)


async def _balances(serving: Serving, context: TenantContext, snapshot_id: UUID | None) -> Balances:
    found = await health_reads.balances(serving, context, snapshot_id)
    if found is not None:
        return found
    if snapshot_id is not None:  # newer ones replaced them, and retention deleted them
        raise InvalidCursor(_GONE)
    raise NoInventoryBalances("no stock balances are loaded; send an inventory file")
