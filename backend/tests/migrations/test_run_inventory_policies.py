"""The inventory policies of a run (issue #455), from its lake table to ClickHouse and through the API. Run `make up`
first, then `pytest -m integration`."""

from __future__ import annotations

import uuid
from typing import Any

import pyarrow as pa
import pytest
from test_demand_snapshots import committed
from test_forecast_runs import ACTOR
from test_ingestion import new_tenant
from test_inventory_policies import computed, own, registered, sales, save
from test_run_reads import Review, reviewing
from test_segments import BY_CUSTOMER

from horizon.core.clickhouse import provision_tenant
from horizon.core.lake import TenantLake
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.modules.forecasting import api as forecasting
from horizon.modules.forecasting.application import runs
from horizon.modules.inventory import api as inventory

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

COUNT = "SELECT count() AS n FROM inventory_policies WHERE run_id = {r:UUID}"


def policy(item: str, location: str | None = None, demand_type: str | None = None, **values: Any) -> dict[str, Any]:  # noqa: ANN401
    """A row of the lake table, for an item-location that got no levels."""
    row: dict[str, Any] = {field.name: None for field in inventory.POLICIES_SCHEMA}
    row |= {"item_code": item, "location_code": location, "demand_type": demand_type, "segment": "AX"}
    row |= {"service_level": 0.98, "service_level_basis": "segment", "uncomputed": "no_lead_time"}
    row |= {"lead_time_deviation_days": 0.0, "lead_time_deviation_basis": "constant"}
    row |= {"review_days": 7.0, "review_basis": "standard"}
    row |= {"period_correlation": 0.0, "period_correlation_basis": "none"}
    row |= {"series_correlation": 0.0, "series_correlation_basis": "none"}
    return row | values


async def store(storage: ObjectStorage, tenant: TenantContext, run_id: uuid.UUID, *rows: dict[str, Any]) -> None:
    """What the inventory module's step of the run leaves in the lake."""
    lake = TenantLake(storage, tenant)
    table = pa.Table.from_pylist(list(rows), schema=inventory.POLICIES_SCHEMA)
    await lake.write_table(lake.layout.forecast_run_table(run_id, inventory.POLICIES), table)


async def project(r: Review, run_id: uuid.UUID) -> Any:  # noqa: ANN401
    s = r.serving
    return await forecasting.project_run(r.work, r.storage, s.clickhouse, s.identities, r.acme, run_id)


async def listed(r: Review, run_id: uuid.UUID, **params: str) -> list[dict[str, Any]]:
    """Every row of the list, page by page."""
    found, cursor = [], None
    while True:
        answer = await r.get(
            f"/forecast-runs/{run_id}/inventory-policies", **params, **({"cursor": cursor} if cursor else {})
        )
        assert answer.status_code == 200, answer.text
        found += answer.json()["items"]
        cursor = answer.json()["next_cursor"]
        if cursor is None:
            return found


def test_a_run_lists_its_policies_by_page_and_by_item(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(r: Review) -> None:
        snapshot = await committed(r.acme, sales(), BY_CUSTOMER)
        await save(r.acme, [own("A", "L1", lead_time_days=10), own("B", "L1", lead_time_days=3)])
        run_id = await registered(r.work, r.acme, snapshot)
        lake = await computed(r.work, r.storage, r.acme, run_id)
        digest = await runs.verify_run(r.storage, r.acme, run_id, ["forecast", inventory.POLICIES])
        await runs.complete_run(r.work, r.acme, run_id, digest, actor=ACTOR)
        await project(r, run_id)

        rows = await listed(r, run_id, limit="1")
        assert [row["item_code"] for row in rows] == ["A", "B", "C"]
        for row in rows:  # every number and basis of the lake, as it is there
            assert row == lake[row["item_code"]]
        assert rows[0]["safety_stock"] > 0 and rows[2]["uncomputed"] == "no_lead_time"
        assert await listed(r, run_id, item_code="B") == rows[1:2]
        assert await listed(r, run_id, item_code="b") == []  # an item it does not have, not a run without policies

    reviewing(tenants, scenario)


def test_a_completed_run_loads_its_policies_with_its_projections(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(r: Review) -> None:
        run_id = await r.run(project=False)
        await store(r.storage, r.acme, run_id, policy("A"), policy("B", "L1"), policy("B", "L2"))
        first = await project(r, run_id)
        assert await project(r, run_id) == first
        assert await r.serving.count(r.acme.tenant_id, COUNT, {"r": run_id}) == 3

        # A run whose load was recorded before the policies had a projection gets them when it is loaded again.
        before = await r.run()
        await store(r.storage, r.acme, before, policy("A"))
        await project(r, before)
        assert [row["item_code"] for row in await listed(r, before)] == ["A"]

    reviewing(tenants, scenario)


def test_pages_stop_between_locations_and_demand_types(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(r: Review) -> None:
        run_id = await r.run(project=False)
        keys = [("A", None, None), ("A", "L1", "order"), ("A", "L1", "shipment"), ("A", "L2", None), ("É'", "L1", None)]
        await store(r.storage, r.acme, run_id, *(policy(*key) for key in reversed(keys)))
        await project(r, run_id)
        for limit in ("1", "2", "5"):
            rows = await listed(r, run_id, limit=limit)
            assert [(row["item_code"], row["location_code"], row["demand_type"]) for row in rows] == keys
        assert len(await listed(r, run_id, limit="1", item_code="A")) == 4
        assert len(await listed(r, run_id, item_code="É'")) == 1

    reviewing(tenants, scenario)


def test_a_basis_the_api_does_not_know_is_answered_as_it_is(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(r: Review) -> None:
        run_id = await r.run(project=False)
        new = {"lead_time_basis": "a_later_one", "review_basis": "another", "uncomputed": "a_later_reason"}
        await store(r.storage, r.acme, run_id, policy("A", **new))
        await project(r, run_id)
        (row,) = await listed(r, run_id)
        assert {name: row[name] for name in new} == new

    reviewing(tenants, scenario)


def test_a_run_without_policies_to_read_says_why(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(r: Review) -> None:
        before, waiting = await r.run(), await r.run(project=False)
        for run_id, params, status, code in (
            (before, {}, 409, "run_without_inventory_policies"),
            (before, {"item_code": "A"}, 409, "run_without_inventory_policies"),
            (waiting, {}, 409, "run_not_projected"),
            (uuid.uuid4(), {}, 404, "run_not_found"),
            (before, {"cursor": "x"}, 400, "invalid_cursor"),
        ):
            answer = await r.get(f"/forecast-runs/{run_id}/inventory-policies", **params)
            assert (answer.status_code, answer.json()["code"]) == (status, code)

    reviewing(tenants, scenario)


def test_another_tenant_reads_no_policies(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(r: Review) -> None:
        run_id = await r.run(project=False)
        await store(r.storage, r.acme, run_id, policy("A"))
        await project(r, run_id)
        globex = await new_tenant(r.tenants, "globex")
        s = r.serving
        await provision_tenant(s.clickhouse, s.admin, s.identities, globex.tenant_id)

        everything = "SELECT count() AS n FROM inventory_policies"
        assert await s.count(r.acme.tenant_id, everything) == 1
        assert await s.count(globex.tenant_id, everything) == 0
        answer = await r.get(f"/forecast-runs/{run_id}/inventory-policies", globex)
        assert (answer.status_code, answer.json()["code"]) == (404, "run_not_found")

    reviewing(tenants, scenario)
