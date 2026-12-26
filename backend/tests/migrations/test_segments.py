"""The ABC × XYZ segments of a forecast run (issue #111), on a migrated throwaway database and the local stack. Run
`make up` first, then `pytest -m integration`."""

from __future__ import annotations

import uuid
from dataclasses import replace
from typing import Any

import pytest
from test_backtest_runs import SETTINGS, WEEKS, week
from test_demand_snapshots import committed
from test_ingestion import ACTOR, new_tenant, runtime
from test_inventory_snapshots import body as balances
from test_inventory_snapshots import committed as committed_inventory
from test_series_profiles import NO_EVENTS, run

from horizon.core.canonical.contracts import Grain
from horizon.core.db_roles import API
from horizon.core.lake import InvalidLakePath
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.forecasting import api as forecasting
from horizon.modules.forecasting.application import runs
from horizon.modules.ingestion import api as ingestion
from horizon.modules.inventory import api as inventory
from horizon.modules.inventory.application.settings import save_settings

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

RUN = forecasting.RunSettings(window=WEEKS, backtest=SETTINGS, cleansing=NO_EVENTS, challengers=("ets",))
BY_CUSTOMER = ingestion.ColumnMapping(
    dataset="demand_history",
    columns={
        **{"item_code": "sku", "location_code": "site", "customer_code": "customer"},
        **{"period_start": "week", "quantity": "qty", "value": "value"},
    },
    constants={"observation_state": "observed"},
    grain=Grain(frozenset({"item_code", "location_code", "customer_code"}), "week"),
)
OWN = inventory.SegmentationSettings(
    0.5, 0.6, 0.01, 0.02, {**inventory.SegmentationSettings().service_levels, "AZ": 0.51, "CZ": 0.52}
)


def sales(value: bool = True) -> bytes:
    """By customer. Item A sells 10 a week in two halves worth 90; B sells 0 and 12 in turns worth 2 a unit; C sells in
    the last two weeks only."""
    rows = ["sku,site,customer,week,qty,value"]
    for number in range(WEEKS):
        for customer in ("1", "2"):
            rows.append(f"A,L1,{customer},{week(number)},5,{45 if value else ''}")
        sold = 12 * (number % 2)
        rows.append(f"B,L1,1,{week(number)},{sold},{2 * sold if value else ''}")
        if number >= WEEKS - 2:
            rows.append(f"C,L2,1,{week(number)},1,{1 if value else ''}")
    return ("\n".join(rows) + "\n").encode()


async def profiled(
    work: UnitOfWork, storage: ObjectStorage, tenant: TenantContext, snapshot: Any, stock: uuid.UUID | None = None
) -> uuid.UUID:
    """A run as it is when the step comes: registered and profiled. The step does not read the forecasts."""
    settings = replace(RUN, inventory=stock is not None)
    plan = forecasting.RunManifest("default", snapshot.id, week(WEEKS), 4, settings.configuration(), stock)
    run_id = uuid.uuid4()
    await runs.register_run(work, tenant, run_id, plan, code_version="test", actor=ACTOR)
    await forecasting.profile_series(work, storage, tenant, run_id, settings.profiling(plan))
    return run_id


async def segments(storage: ObjectStorage, tenant: TenantContext, run_id: uuid.UUID) -> dict[str, dict[str, Any]]:
    rows = (await inventory.read_segments(storage, tenant, run_id)).to_pylist()
    found = {row["item_code"]: row for row in rows}
    assert len(found) == len(rows)
    return found


async def save(tenant: TenantContext, settings: inventory.SegmentationSettings) -> None:
    async with runtime(API) as (work, _):
        await save_settings(work, tenant, settings, actor=ACTOR)


def test_every_item_location_of_a_run_has_a_segment_and_a_service_level(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        run_id = await profiled(work, storage, acme, await committed(acme, sales(), BY_CUSTOMER))
        assert await inventory.segment_run(work, storage, acme, run_id) == [inventory.SEGMENTS]
        found = await segments(storage, acme, run_id)
        # Worth 2700, 360 and 2 of 3062: A crosses the first cut, and B starts at 88 %, below the second.
        assert {item: row["abc"] + row["xyz"] for item, row in found.items()} == {"A": "AX", "B": "BZ", "C": "CZ"}
        assert {item: row["service_level"] for item, row in found.items()} == {"A": 0.98, "B": 0.92, "C": 0.85}
        assert [found[item]["worth"] for item in "ABC"] == [2700, 360, 2] and found["A"]["worth_basis"] == "value"
        assert found["A"]["variation"] == 0 and found["B"]["variation"] == pytest.approx((30 / 29) ** 0.5)
        assert (found["C"]["variation"], found["C"]["unmeasured"]) == (None, "short_history")
        assert [found[item]["location_code"] for item in "ABC"] == ["L1", "L1", "L2"]
        assert found["A"]["demand_type"] is None

    run(tenants, scenario)


def test_a_history_without_values_is_classed_by_quantity(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        run_id = await profiled(work, storage, acme, await committed(acme, sales(value=False), BY_CUSTOMER))
        await inventory.segment_run(work, storage, acme, run_id)
        found = await segments(storage, acme, run_id)
        assert [(row["worth"], row["worth_basis"]) for row in found.values()] == [
            (300, "quantity"),
            (180, "quantity"),
            (2, "quantity"),
        ]

    run(tenants, scenario)


def test_a_stockout_the_run_found_does_not_make_demand_look_variable(
    migrated: str, tenants: list[TenantContext]
) -> None:
    rows = ["sku,week,qty", *(f"A,{week(n)},{0 if n in (12, 13) else 10}" for n in range(WEEKS))]
    body = ("\n".join(rows) + "\n").encode()

    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        snapshot = await committed(acme, body)
        stock = await committed_inventory(
            acme, balances(*(("A", week(n), 0 if n in (12, 13, 14) else 50) for n in range(WEEKS + 1)))
        )
        plain = await profiled(work, storage, acme, snapshot)
        told = await profiled(work, storage, acme, snapshot, stock.id)
        for run_id in (plain, told):
            await inventory.segment_run(work, storage, acme, run_id)
        assert (await segments(storage, acme, plain))["A"]["variation"] > 0.2
        assert (await segments(storage, acme, told))["A"]["variation"] == 0

    run(tenants, scenario)


def test_a_run_uses_the_tenants_own_thresholds(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        await save(acme, OWN)
        run_id = await profiled(work, storage, acme, await committed(acme, sales(), BY_CUSTOMER))
        await inventory.segment_run(work, storage, acme, run_id)
        found = await segments(storage, acme, run_id)
        assert found["B"]["abc"] + found["B"]["xyz"] == "CZ" and found["B"]["service_level"] == 0.52

    run(tenants, scenario)


def test_new_thresholds_change_the_next_run_and_not_the_ones_before(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        snapshot = await committed(acme, sales(), BY_CUSTOMER)
        done, waiting = [await profiled(work, storage, acme, snapshot) for _ in range(2)]
        await inventory.segment_run(work, storage, acme, done)
        before = await segments(storage, acme, done)
        await save(acme, OWN)
        after = await profiled(work, storage, acme, snapshot)
        for run_id in (done, waiting, after):  # `done` again, as a retry; `waiting` was registered before the save
            await inventory.segment_run(work, storage, acme, run_id)
        assert await segments(storage, acme, done) == await segments(storage, acme, waiting) == before
        assert (await segments(storage, acme, after))["B"]["abc"] == "C" != before["B"]["abc"]

    run(tenants, scenario)


def test_another_tenants_run_is_neither_segmented_nor_read(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        globex = await new_tenant(tenants, "globex")
        run_id = await profiled(work, storage, acme, await committed(acme, sales(), BY_CUSTOMER))
        with pytest.raises(forecasting.RunNotFound):
            await inventory.segment_run(work, storage, globex, run_id)
        await inventory.segment_run(work, storage, acme, run_id)
        with pytest.raises(InvalidLakePath):
            await inventory.read_segments(storage, globex, run_id)

    run(tenants, scenario)
