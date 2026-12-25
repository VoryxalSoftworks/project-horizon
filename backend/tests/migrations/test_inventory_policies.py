"""The safety stock and reorder points of a forecast run, and what a tenant sets for them (issue #33), on a migrated
throwaway database and the local stack. Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

import pytest
from scipy.stats import gamma
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from test_backtest_runs import WEEKS, week
from test_demand_snapshots import committed
from test_ingestion import ACTOR, new_tenant, runtime
from test_segmentation_settings import PLANNER, with_tenants
from test_segments import BY_CUSTOMER, RUN
from test_series_profiles import run
from test_upload_routes import VIEWER, Api

from horizon.core.db_roles import API, WORKER
from horizon.core.lake import InvalidLakePath
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.forecasting import api as forecasting
from horizon.modules.forecasting.application import runs
from horizon.modules.inventory import api as inventory
from horizon.modules.inventory.application.policies import save_defaults, save_policies
from horizon.modules.inventory.domain.policies import ItemLocation, ItemLocationPolicy, PolicyValues

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

DEFAULTS, POLICIES = "/v1/inventory/policy-defaults", "/v1/inventory/policies"
LEVELS = ("expected_demand", "lead_time_demand", "deviation", "order_up_to", "safety_stock", "reorder_point")


def sales() -> bytes:
    """A sells 8 to 12 a week to each of two customers, B sells 6 every third week and C in the last two weeks."""
    rows = ["sku,site,customer,week,qty,value"]
    for number in range(WEEKS):
        for customer, shift in (("1", 0), ("2", 2)):
            sold = 8 + (3 * number + shift) % 5
            rows.append(f"A,L1,{customer},{week(number)},{sold},{9 * sold}")
        rare = 0 if number % 3 else 6
        rows.append(f"B,L1,1,{week(number)},{rare},{rare}")
        if number >= WEEKS - 2:
            rows.append(f"C,L2,1,{week(number)},7,7")
    return ("\n".join(rows) + "\n").encode()


async def registered(work: UnitOfWork, tenant: TenantContext, snapshot: Any) -> uuid.UUID:  # noqa: ANN401
    plan = forecasting.RunManifest("default", snapshot.id, week(WEEKS), 4, RUN.configuration())
    run_id = uuid.uuid4()
    await runs.register_run(work, tenant, run_id, plan, code_version="test", actor=ACTOR)
    return run_id


async def computed(
    work: UnitOfWork, storage: ObjectStorage, tenant: TenantContext, run_id: uuid.UUID
) -> dict[str, dict[str, Any]]:
    """The run's policies by item, after the steps before them and the one under test."""
    await runs.compute_run(work, storage, tenant, run_id)
    await inventory.segment_run(work, storage, tenant, run_id)
    assert await inventory.compute_levels(work, storage, tenant, run_id) == [inventory.POLICIES]
    return await policies(storage, tenant, run_id)


async def policies(storage: ObjectStorage, tenant: TenantContext, run_id: uuid.UUID) -> dict[str, dict[str, Any]]:
    rows = (await inventory.read_run_policies(storage, tenant, run_id)).to_pylist()
    found = {row["item_code"]: row for row in rows}
    assert len(found) == len(rows)
    return found


async def save(tenant: TenantContext, own: Sequence[ItemLocationPolicy] = (), **defaults: float) -> None:
    async with runtime(API) as (work, _):
        if defaults:
            await save_defaults(work, tenant, PolicyValues(**defaults), actor=ACTOR)
        if own:
            await save_policies(work, tenant, own, actor=ACTOR)


def own(item: str, location: str, **values: float) -> ItemLocationPolicy:
    return ItemLocationPolicy(ItemLocation(item, location), PolicyValues(**values))


def test_every_item_location_of_a_run_has_a_policy(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        snapshot = await committed(acme, sales(), BY_CUSTOMER)
        await save(acme, lead_time_days=10, lead_time_deviation_days=2)
        run_id = await registered(work, acme, snapshot)
        found = await computed(work, storage, acme, run_id)
        assert {item: row["location_code"] for item, row in found.items()} == {"A": "L1", "B": "L1", "C": "L2"}
        assert {row["uncomputed"] for row in found.values()} == {None}
        assert (found["A"]["demand_class"], found["A"]["method"]) == ("smooth", "gamma")
        assert (found["B"]["demand_class"], found["B"]["method"]) == ("intermittent", "simulation")
        assert (found["C"]["demand_class"], found["C"]["method"]) == (None, "gamma")
        assert found["A"]["safety_stock"] > 0 and found["A"]["order_up_to"] > found["A"]["reorder_point"]

        forecast = (await forecasting.read_forecast(storage, acme, run_id)).to_pylist()
        weekly = [sum(r["forecast"] for r in forecast if r["item_code"] == "A" and r["lag"] == n) for n in (1, 2, 3)]
        assert found["A"]["expected_demand"] == pytest.approx(weekly[0] + weekly[1] + weekly[2] * 3 / 7)  # 17 days
        assert found["A"]["lead_time_demand"] == pytest.approx(weekly[0] + weekly[1] * 3 / 7)

    run(tenants, scenario)


def test_a_row_gives_the_same_level_again_from_its_own_numbers(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        snapshot = await committed(acme, sales(), BY_CUSTOMER)
        await save(acme, lead_time_days=10)
        found = await computed(work, storage, acme, await registered(work, acme, snapshot))
        for row in found.values():
            assert row["safety_stock"] == pytest.approx(row["order_up_to"] - row["expected_demand"])
            assert row["reorder_point"] == pytest.approx(row["lead_time_demand"] + row["safety_stock"])
            assert row["period_correlation_basis"] in ("demand_class", "all", "none")
        steady = found["A"]
        mean, variance = steady["expected_demand"], steady["deviation"] ** 2
        level = gamma.ppf(steady["service_level"], mean**2 / variance, scale=variance / mean)
        assert steady["order_up_to"] == pytest.approx(level)
        bases = ("service_level_basis", "lead_time_basis", "lead_time_deviation_basis", "review_basis")
        assert [steady[name] for name in bases] == ["segment", "default", "constant", "standard"]
        assert (steady["lead_time_days"], steady["lead_time_deviation_days"], steady["review_days"]) == (10, 0, 7)

    run(tenants, scenario)


def test_the_level_is_the_segments_until_it_is_overridden(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        snapshot = await committed(acme, sales(), BY_CUSTOMER)
        await save(acme, lead_time_days=10)
        before = await registered(work, acme, snapshot)
        await save(acme, [own("A", "L1", service_level=0.999), own("B", "L1", lead_time_days=3, review_days=0)])
        after = await registered(work, acme, snapshot)
        first, then = [await computed(work, storage, acme, run_id) for run_id in (before, after)]

        levels = inventory.SegmentationSettings().service_levels
        assert all(row["service_level"] == levels[row["segment"]] for row in first.values())
        assert {row["service_level_basis"] for row in first.values()} == {"segment"}
        assert (then["A"]["service_level"], then["A"]["service_level_basis"]) == (0.999, "item_location")
        assert then["A"]["segment"] == first["A"]["segment"] and then["A"]["safety_stock"] > first["A"]["safety_stock"]
        assert (then["A"]["lead_time_days"], then["A"]["lead_time_basis"]) == (10, "default")
        assert (then["B"]["lead_time_days"], then["B"]["lead_time_basis"]) == (3, "item_location")
        assert (then["B"]["review_days"], then["B"]["review_basis"]) == (0, "item_location")
        assert then["C"] == first["C"]

    run(tenants, scenario)


def test_an_override_counts_from_the_next_run_and_a_repeated_step_changes_nothing(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        snapshot = await committed(acme, sales(), BY_CUSTOMER)
        await save(acme, [own("A", "L1", lead_time_days=10)])
        run_id = await registered(work, acme, snapshot)
        first = await computed(work, storage, acme, run_id)
        await save(acme, [own("A", "L1", lead_time_days=20)], lead_time_days=5)
        assert await inventory.compute_levels(work, storage, acme, run_id) == [inventory.POLICIES]
        assert await policies(storage, acme, run_id) == first
        assert first["A"]["lead_time_days"] == 10

    run(tenants, scenario)


def test_a_missing_lead_time_is_said_and_not_invented(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        snapshot = await committed(acme, sales(), BY_CUSTOMER)
        await save(acme, [own("A", "L1", lead_time_days=14), own("C", "L2", lead_time_days=28)])
        found = await computed(work, storage, acme, await registered(work, acme, snapshot))
        reasons = {item: row["uncomputed"] for item, row in found.items()}
        assert reasons == {"A": None, "B": "no_lead_time", "C": "horizon_too_short"}  # 28 + 7 days, of 28 forecast
        assert all(found[item][name] is None for item in "BC" for name in (*LEVELS, "method"))
        assert found["B"]["lead_time_days"] is found["B"]["lead_time_basis"] is None
        assert found["B"]["service_level"] > 0

    run(tenants, scenario)


def test_another_tenants_run_has_no_policies_to_compute_or_read(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        globex = await new_tenant(tenants, "globex")
        run_id = await registered(work, acme, await committed(acme, sales(), BY_CUSTOMER))
        await computed(work, storage, acme, run_id)
        with pytest.raises(forecasting.RunNotFound):
            await inventory.compute_levels(work, storage, globex, run_id)
        with pytest.raises(InvalidLakePath):
            await inventory.read_run_policies(storage, globex, run_id)

    run(tenants, scenario)


async def read(api: Api, tenant: TenantContext, path: str) -> Any:  # noqa: ANN401
    response = await api.http.get(path, headers=api.caller(tenant, VIEWER))
    assert response.status_code == 200, response.text
    return response.json()


def body(item: str, location: str | None = None, **values: float) -> dict[str, Any]:
    empty = dict.fromkeys(("lead_time_days", "lead_time_deviation_days", "review_days", "service_level"))
    return {"item_code": item, "location_code": location, **empty, **values}


def test_an_override_is_audited(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api, acme: TenantContext, _: TenantContext) -> None:
        me = api.caller(acme, PLANNER)
        given = [body("A", "L1", service_level=0.99), body("B", lead_time_days=3)]
        for path, sent, answer in (
            (POLICIES, {"policies": given}, {"changed": 2}),
            (POLICIES, {"policies": given}, {"changed": 0}),
            (POLICIES, {"policies": [*given[:1], body("B")]}, {"changed": 1}),
            (DEFAULTS, {"lead_time_days": 9}, None),
            (DEFAULTS, {"lead_time_days": 9}, None),
        ):
            saved = await api.http.put(path, json=sent, headers=me)
            assert saved.status_code == 200, saved.text
            assert answer is None or saved.json() == answer
        async with runtime(API) as (work, _lake), work.transaction(acme) as connection:
            events = await connection.execute(
                text("SELECT details FROM audit.events WHERE action = 'inventory_policies.changed'")
            )
            told = sorted(events.scalars(), key=str)
            assert told == [{"defaults": True}, {"item_locations": 1}, {"item_locations": 2}]
            rows = await connection.execute(text("SELECT count(*) FROM inventory.policies"))
            assert rows.scalar_one() == 4  # the history stays

    with_tenants(tenants, scenario)


def test_policies_are_listed_by_page_and_item_until_they_are_cleared(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(api: Api, acme: TenantContext, _: TenantContext) -> None:
        me = api.caller(acme, PLANNER)
        assert await read(api, acme, POLICIES) == {"items": [], "next_cursor": None}
        assert set((await read(api, acme, DEFAULTS)).values()) == {None}
        given = [body("A", lead_time_days=1), body("A", "L1", review_days=0), body("B", "L1", service_level=0.9)]
        assert (await api.http.put(POLICIES, json={"policies": given}, headers=me)).status_code == 200
        assert (await api.http.put(DEFAULTS, json={"lead_time_days": 4}, headers=me)).status_code == 200
        first = await read(api, acme, f"{POLICIES}?limit=2")
        rest = await read(api, acme, f"{POLICIES}?limit=2&cursor={first['next_cursor']}")
        assert first["items"] + rest["items"] == given and rest["next_cursor"] is None
        assert (await read(api, acme, f"{POLICIES}?item_code=A"))["items"] == given[:2]
        assert (await read(api, acme, DEFAULTS))["lead_time_days"] == 4
        await api.http.put(POLICIES, json={"policies": [body("A")]}, headers=me)
        assert (await read(api, acme, POLICIES))["items"] == given[1:]

    with_tenants(tenants, scenario)


def test_policies_that_make_no_sense_are_refused_whole(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api, acme: TenantContext, _: TenantContext) -> None:
        me = api.caller(acme, PLANNER)
        created = await api.http.post(
            "/v1/items",
            json={"item_code": "A", "description": "Anvil", "uom": "UN"},
            headers=api.caller(acme, ("planning-admin",)),
        )
        assert created.status_code == 201, created.text
        good = body("A", lead_time_days=2)
        for given, code in (
            ([good, good], "invalid_inventory_policy"),
            ([good, body("GONE", lead_time_days=2)], "unknown_item_locations"),
            ([good, body("A", service_level=98)], "validation_failed"),  # not a percentage
            ([good, body("A", lead_time_days=-1)], "validation_failed"),
            ([], "validation_failed"),
        ):
            refused = await api.http.put(POLICIES, json={"policies": given}, headers=me)
            assert (refused.status_code, refused.json()["code"]) == (422, code), given
        level = await api.http.put(DEFAULTS, json={"service_level": 0.9}, headers=me)
        assert (level.status_code, level.json()["code"]) == (422, "validation_failed")
        assert (await read(api, acme, POLICIES))["items"] == []

    with_tenants(tenants, scenario)


def test_saving_policies_needs_the_inventory_policies_permission(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api, acme: TenantContext, _: TenantContext) -> None:
        for path, sent in ((POLICIES, {"policies": [body("A", lead_time_days=1)]}), (DEFAULTS, {"review_days": 1})):
            refused = await api.http.put(path, json=sent, headers=api.caller(acme, VIEWER))
            assert refused.status_code == 403
        assert (await read(api, acme, POLICIES))["items"] == []

    with_tenants(tenants, scenario)


def test_a_tenant_does_not_see_or_change_anothers_policies(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api, acme: TenantContext, globex: TenantContext) -> None:
        saved = await api.http.put(
            POLICIES, json={"policies": [body("A", lead_time_days=1)]}, headers=api.caller(acme, PLANNER)
        )
        assert saved.status_code == 200, saved.text
        assert (await read(api, globex, POLICIES))["items"] == []
        for role in (API, WORKER):
            async with runtime(role) as (work, _):
                async with work.transaction(globex) as connection:
                    seen = await connection.execute(text("SELECT count(*) FROM inventory.policies"))
                    assert seen.scalar_one() == 0
                with pytest.raises(DBAPIError):
                    async with work.transaction(globex) as connection:
                        await connection.execute(
                            text(
                                "INSERT INTO inventory.policies (tenant_id, id, save_id, item_code, location_code)"
                                " VALUES (:tenant, gen_random_uuid(), gen_random_uuid(), 'A', '')"
                            ),
                            {"tenant": acme.tenant_id},
                        )
                with pytest.raises(DBAPIError):
                    async with work.transaction(acme) as connection:
                        await connection.execute(text("UPDATE inventory.policies SET lead_time_days = 2"))

    with_tenants(tenants, scenario)
