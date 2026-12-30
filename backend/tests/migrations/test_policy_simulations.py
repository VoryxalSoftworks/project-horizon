"""Simulations of inventory policies (issue #128), from the request to the results, on a migrated throwaway database and
the local stack. Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import date, timedelta
from typing import Any

import httpx
import pyarrow as pa
import pytest
from sqlalchemy import text
from temporalio.worker import Worker
from test_demand_snapshots import committed
from test_ingestion import ACTOR, grants, new_tenant, runtime
from test_inventory_snapshots import body as balances
from test_inventory_snapshots import committed as committed_inventory
from test_master_data_commit import committed as committed_master_data
from test_run_inventory_policies import policy, store
from test_segments import BY_CUSTOMER, RUN
from test_series_profiles import inputs
from test_upload_routes import VIEWER, Api, HeaderIdentity, until

from horizon.core.db_roles import API, WORKER
from horizon.core.http.errors import WorkflowsUnavailable
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.settings import load_settings
from horizon.core.temporal import connect
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.runs import GrantRuns
from horizon.entrypoints.api import create_app
from horizon.ml.panel import OBSERVED
from horizon.modules.forecasting import api as forecasting
from horizon.modules.forecasting.application import runs
from horizon.modules.ingestion import api as ingestion
from horizon.modules.inventory import api as inventory
from horizon.modules.inventory.application import simulate as simulation
from horizon.modules.inventory.domain.errors import SimulationTooLarge
from horizon.modules.inventory.http import simulations as routes

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

ROUTE = "/v1/policy-simulations"
PLANNER = ("supply-planner",)
WINDOW = 104
FIRST = date(2024, 1, 1)  # two years that are over: a file with later periods is refused
MASTER = ingestion.ColumnMapping(
    dataset="items",
    columns={
        "item_code": "sku",
        "description": "name",
        "uom": "unit",
        "lifecycle_status": "status",
        "unit_cost": "cost",
    },
)
SUPPLY = ingestion.ColumnMapping(
    dataset="item_locations",
    columns={
        **{"item_code": "sku", "location_code": "site"},
        **{"minimum_order_quantity": "minimum", "lot_multiple": "lot"},
    },
)
FASTER = {"name": "faster supplier", "lead_time_days": 3}
SAFER = {"name": "safer", "service_levels": {"AX": 0.999}}


def week(number: int) -> date:
    return FIRST + timedelta(days=7 * number)


def sales(low: int | None = None) -> bytes:
    """A sells 63 to 77 a week in two rows, and 7 in week `low`; B sells 21 every third week, and C 35 a week."""
    rows = ["sku,site,customer,week,qty,value"]
    for number in range(WINDOW):
        steady = 7 if number == low else 63 + (5 * number) % 15
        rows.append(f"A,01,1,{week(number)},{steady - 3},1")
        rows.append(f"A,01,2,{week(number)},3,1")
        rows.append(f"B,01,1,{week(number)},{0 if number % 3 else 21},1")
        rows.append(f"C,02,1,{week(number)},35,1")
    return ("\n".join(rows) + "\n").encode()


@dataclass
class Tenant:
    """A tenant with a completed run of three item-locations, which the API and the worker act on."""

    api: Api
    work: UnitOfWork
    storage: ObjectStorage
    acme: TenantContext
    run_id: uuid.UUID

    async def ask(self, *policies: dict[str, Any], roles: tuple[str, ...] = PLANNER, **more: Any) -> httpx.Response:  # noqa: ANN401
        headers = self.api.caller(self.acme, roles) | more.pop("headers", {})
        body = {"run_id": str(self.run_id), "policies": list(policies or (FASTER,)), **more}
        return await self.api.http.post(ROUTE, json=body, headers=headers)

    async def asked(self, *policies: dict[str, Any], **more: Any) -> str:  # noqa: ANN401
        made = await self.ask(*policies, **more)
        assert made.status_code == 202, made.text
        id_: str = made.json()["id"]
        assert made.headers["location"] == f"{ROUTE}/{id_}"
        return id_

    async def read(self, id_: str) -> dict[str, Any]:
        found = await self.api.http.get(f"{ROUTE}/{id_}", headers=self.api.caller(self.acme, VIEWER))
        assert found.status_code == 200, found.text
        told: dict[str, Any] = found.json()
        return told

    async def simulated(self, *policies: dict[str, Any], **more: Any) -> dict[str, Any]:  # noqa: ANN401
        id_ = await self.asked(*policies, **more)
        await simulation.simulate(self.work, self.storage, self.acme, uuid.UUID(id_), actor=ACTOR)
        found = await self.read(id_)
        assert found["status"] == "completed", found
        return found

    async def events(self) -> list[tuple[str, dict[str, Any]]]:
        async with runtime(API) as (work, _), work.transaction(self.acme) as connection:  # only the API reads it
            rows = await connection.execute(
                text(
                    "SELECT action, details FROM audit.events WHERE target_type = 'policy_simulation' "
                    "ORDER BY occurred_at, id"
                )
            )
            return [(action, details) for action, details in rows]


async def completed(
    work: UnitOfWork, storage: ObjectStorage, acme: TenantContext, *policies: dict[str, Any], low: int | None = None
) -> uuid.UUID:
    """A completed run with these inventory policies. In week `low` A was out of stock."""
    snapshot = await committed(acme, sales(low), BY_CUSTOMER)
    settings = replace(RUN, window=WINDOW)
    run_id = uuid.uuid4()
    plan = forecasting.RunManifest("default", snapshot.id, week(WINDOW), 4, settings.configuration())
    await runs.register_run(work, acme, run_id, plan, code_version="test", actor=ACTOR)
    given = replace(inputs(snapshot.id), as_of=week(WINDOW), window=WINDOW)
    if low is not None:
        empty = await committed_inventory(acme, balances(("A", week(low), 0)))
        given = replace(given, inventory_snapshot_id=empty.id)
    await forecasting.profile_series(work, storage, acme, run_id, given)
    await store(storage, acme, run_id, *policies)
    await runs.complete_run(work, acme, run_id, "0" * 64, actor=ACTOR)
    return run_id


def current() -> list[dict[str, Any]]:
    """The policies of the run: C has no lead time."""
    return [
        policy("A", "01", lead_time_days=14.0, lead_time_deviation_days=4.0),
        policy("B", "01", segment="CZ", service_level=0.85, lead_time_days=14.0),
        policy("C", "02", segment="BX", service_level=0.96),
    ]


def with_run(
    tenants: list[TenantContext], scenario: Callable[[Tenant], Awaitable[None]], *, low: int | None = None
) -> None:
    async def main() -> None:
        acme = await new_tenant(tenants, "acme")
        app = create_app(load_settings())
        app.add_middleware(HeaderIdentity)
        async with (
            runtime(WORKER) as (work, storage),
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api") as http,
        ):
            run_id = await completed(work, storage, acme, *current(), low=low)
            items = "sku,name,unit,status,cost\nA,Anvil,UN,active,2.00\nB,Bolt,UN,active,\nC,Cog,UN,active,4\n"
            await committed_master_data(acme, items.encode(), MASTER)
            await scenario(Tenant(Api(http, app), work, storage, acme, run_id))

    asyncio.run(main())


def group(found: dict[str, Any], segment: str | None = None) -> dict[str, Any]:
    (one,) = [one for one in found["results"] if one["segment"] == segment]
    return {**one, "policies": {policy["name"]: policy for policy in one["policies"]}}


def test_a_simulation_replays_the_demand_of_the_run(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(t: Tenant) -> None:
        found = await t.simulated({**FASTER, "lead_time_deviation_days": 0}, scope={"item_code": "A"})
        one = group(found)
        assert (one["item_locations"], one["unpriced"], found["skipped"]) == (1, 0, {})
        now, fast = one["policies"]["current"], one["policies"]["faster supplier"]
        for result in (now, fast):
            assert 0.8 < result["fill_rate"] <= 1 and 0.7 < result["cycle_service_level"] <= 1
            assert result["average_inventory_value"] == pytest.approx(2 * result["average_inventory_quantity"])
            assert 50 <= result["orders"] <= 52  # one a week of 52
        # A supplier that is never late leaves less to cover. Only a shorter lead time would not: what varies counts.
        assert fast["average_inventory_quantity"] < now["average_inventory_quantity"]

    with_run(tenants, scenario)


def test_the_estimated_demand_of_a_stockout_is_replayed(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(t: Tenant) -> None:
        read = await forecasting.run_demand(
            t.work, t.storage, t.acme, t.run_id, lambda series: series.column("item_code").to_numpy() == "A"
        )
        recorded, estimated = read.panel.quantity.sum(axis=0), read.estimated.sum(axis=0)
        assert recorded[90] == 7 and estimated[90] > 40
        others = [number for number in range(WINDOW) if number != 90]
        assert recorded[others].tolist() == estimated[others].tolist()
        assert (read.panel.state == OBSERVED).all()  # what the run found out is no news to the replay's forecasts

        asked: list[Any] = []
        replay = simulation.replay

        def noted(panel: Any, demand: Any, *more: Any) -> Any:  # noqa: ANN401
            asked.append((panel.quantity[0, 90], demand[0, 90]))
            return replay(panel, demand, *more)

        monkeypatch.setattr(simulation, "replay", noted)
        await t.simulated(scope={"item_code": "A"})
        assert asked == [(7, pytest.approx(estimated[90]))]

    with_run(tenants, scenario, low=90)


def test_policies_are_compared_side_by_side(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(t: Tenant) -> None:
        found = await t.simulated(FASTER, SAFER)
        assert [one["segment"] for one in found["results"]] == [None, "AX", "CZ"]
        assert found["skipped"] == {"no_lead_time": 1}  # C, though one of the policies gives it one
        assert found["policies"][1]["service_levels"] == {"AX": 0.999}
        everyone, steady, rare = (group(found, segment) for segment in (None, "AX", "CZ"))
        assert [one["item_locations"] for one in (everyone, steady, rare)] == [2, 1, 1]
        assert (everyone["unpriced"], rare["unpriced"]) == (1, 1)  # B has no cost
        assert list(everyone["policies"]) == ["current", "faster supplier", "safer"]
        assert everyone["policies"]["current"]["against_current"] is None
        for name in ("faster supplier", "safer"):
            against, own, now = (
                everyone["policies"][name]["against_current"],
                everyone["policies"][name],
                everyone["policies"]["current"],
            )
            for measure in against:
                assert against[measure] == pytest.approx(own[measure] - now[measure])
        safer = steady["policies"]["safer"]["against_current"]
        assert safer["average_inventory_value"] > 0 and safer["stockout_days"] <= 0
        # The segment that a policy does not name stays as the run has it.
        now, same = rare["policies"]["current"], rare["policies"]["safer"]
        assert {**same, "name": "current", "against_current": None} == now
        assert now["fill_rate"] is None and now["average_inventory_value"] is None
        assert everyone["policies"]["current"]["average_inventory_quantity"] is None

    with_run(tenants, scenario)


def test_a_repeated_simulation_gives_the_same_numbers(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(t: Tenant) -> None:
        first = await t.simulated(FASTER, SAFER)
        assert (await t.simulated(FASTER, SAFER))["results"] == first["results"]
        alone = await t.simulated(FASTER, SAFER, scope={"segments": ["AX"], "location_code": "01"})
        one, other = group(alone)["policies"], group(first, "AX")["policies"]
        for name, result in one.items():  # nothing else that is replayed changes an item-location
            for measure in ("fill_rate", "average_inventory_value", "orders", "cycle_service_level"):
                assert result[measure] == pytest.approx(other[name][measure])

    with_run(tenants, scenario)


def test_minimums_and_lots_count_as_they_were_when_it_was_asked_for(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(t: Tenant) -> None:
        free = group(await t.simulated(FASTER, scope={"item_code": "A"}))["policies"]["current"]
        id_ = await t.asked(FASTER, scope={"item_code": "A"})
        await committed_master_data(t.acme, b"sku,site,minimum,lot\nA,01,400,\n", SUPPLY)
        await simulation.simulate(t.work, t.storage, t.acme, uuid.UUID(id_), actor=ACTOR)
        assert group(await t.read(id_))["policies"]["current"] == free
        limited = group(await t.simulated(FASTER, scope={"item_code": "A"}))["policies"]["current"]
        assert limited["orders"] < free["orders"] / 3 and limited["fill_rate"] >= free["fill_rate"]
        assert limited["average_inventory_quantity"] > free["average_inventory_quantity"]

    with_run(tenants, scenario)


def test_a_lost_attempt_writes_nothing(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(t: Tenant) -> None:
        id_ = uuid.UUID(await t.asked())
        read = simulation.read_run_policies

        async def overtaken(*args: Any) -> pa.Table:  # noqa: ANN401
            monkeypatch.setattr(simulation, "read_run_policies", read)
            await simulation.simulate(
                t.work, t.storage, t.acme, id_, actor=ACTOR
            )  # a later attempt, which completes it
            return (await read(*args)).slice(0, 1)

        monkeypatch.setattr(simulation, "read_run_policies", overtaken)
        await simulation.simulate(t.work, t.storage, t.acme, id_, actor=ACTOR)
        done = await t.read(str(id_))
        assert done["status"] == "completed" and group(done)["item_locations"] == 2
        await simulation.simulate(t.work, t.storage, t.acme, id_, actor=ACTOR)
        await simulation.fail(t.work, t.acme, id_, "simulation_failed", actor=ACTOR)
        assert await t.read(str(id_)) == done
        assert [action for action, _ in await t.events()] == [
            "policy_simulation.requested",
            "policy_simulation.completed",
        ]

    with_run(tenants, scenario)


def test_a_scope_that_is_too_large_is_refused(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(t: Tenant) -> None:
        for scope, limit in (({}, 2), ({"location_code": "01"}, 1)):
            id_ = uuid.UUID(await t.asked(scope=scope))
            with pytest.raises(SimulationTooLarge, match=f"{limit + 1} item-locations; a simulation takes up to"):
                await simulation.simulate(t.work, t.storage, t.acme, id_, actor=ACTOR, limit=limit)
            await simulation.fail(t.work, t.acme, id_, SimulationTooLarge.code, actor=ACTOR)
            ended = await t.read(str(id_))
            assert (ended["status"], ended["error_code"]) == ("failed", "simulation_too_large")
            assert ended["results"] is None
        nothing = await t.simulated(scope={"item_code": "gone"})
        assert [one["item_locations"] for one in nothing["results"]] == [0]
        assert group(nothing)["policies"]["current"]["fill_rate"] is None

    with_run(tenants, scenario)


def test_one_simulation_at_a_time(migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario(t: Tenant) -> None:
        key = {"Idempotency-Key": str(uuid.uuid4())}
        first = await t.asked(headers=key)
        again = await t.ask(headers=key)
        assert (again.status_code, again.json()["id"]) == (202, first)  # the same request
        started: list[uuid.UUID] = []

        async def start(_: Any, __: Any, id_: uuid.UUID) -> None:  # noqa: ANN401
            started.append(id_)

        with monkeypatch.context() as patched:
            patched.setattr(routes, "start_simulation", start)
            busy = await t.ask()
        assert (busy.status_code, busy.json()["code"]) == (409, "simulation_running")
        assert started == [uuid.UUID(first)]  # started again, if its workflow was lost
        await simulation.fail(t.work, t.acme, uuid.UUID(first), "simulation_failed", actor=ACTOR)
        assert await t.asked() != first

    with_run(tenants, scenario)


def test_earlier_simulations_are_listed(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(t: Tenant) -> None:
        async def page(**query: Any) -> dict[str, Any]:  # noqa: ANN401
            found = await t.api.http.get(ROUTE, params=query, headers=t.api.caller(t.acme, VIEWER))
            assert found.status_code == 200, found.text
            told: dict[str, Any] = found.json()
            return told

        assert await page() == {"items": [], "next_cursor": None}
        done = await t.simulated(FASTER, SAFER, scope={"segments": ["AX"], "location_code": "01"})
        failed = await t.asked()
        await simulation.fail(t.work, t.acme, uuid.UUID(failed), "simulation_failed", actor=ACTOR)
        running = await t.asked(SAFER)

        newest = await page(limit=2)
        oldest = await page(limit=2, cursor=newest["next_cursor"])
        rows = [*newest["items"], *oldest["items"]]
        assert [(row["id"], row["status"], row["error_code"]) for row in rows] == [
            (running, "running", None),
            (failed, "failed", "simulation_failed"),
            (done["id"], "completed", None),
        ]
        assert oldest["next_cursor"] is None
        assert rows[-1] == {name: value for name, value in done.items() if name not in ("skipped", "results")}

    with_run(tenants, scenario)


def test_only_a_supply_planner_simulates(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(t: Tenant) -> None:
        for roles in (VIEWER, ("demand-planner",)):
            assert (await t.ask(roles=roles)).status_code == 403
        assert await t.events() == []

    with_run(tenants, scenario)


def test_a_request_that_makes_no_sense_is_refused(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(t: Tenant) -> None:
        for policies, code in (
            ([{"name": "same"}], "invalid_simulation"),
            ([{"name": "current", "review_days": 1}], "invalid_simulation"),
            ([FASTER, FASTER], "invalid_simulation"),
            ([{**FASTER, "name": str(number)} for number in range(4)], "validation_failed"),
            ([{"name": "x", "service_levels": {"AX": 98}}], "validation_failed"),
            ([{"name": "x", "service_levels": {"DX": 0.9}}], "validation_failed"),
            ([{"name": "x", "review_days": -1}], "validation_failed"),
        ):
            refused = await t.ask(*policies)
            assert (refused.status_code, refused.json()["code"]) == (422, code), policies
        t.run_id = uuid.uuid4()
        missing = await t.ask()
        assert (missing.status_code, missing.json()["code"]) == (404, "run_not_found")

    with_run(tenants, scenario)


def test_each_simulation_is_audited(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(t: Tenant) -> None:
        await t.simulated(FASTER, SAFER)
        lost = uuid.UUID(await t.asked())
        await simulation.fail(t.work, t.acme, lost, "simulation_failed", actor=ACTOR)
        assert await t.events() == [
            ("policy_simulation.requested", {"run_id": str(t.run_id), "policies": 2}),
            ("policy_simulation.completed", {"item_locations": 2}),
            ("policy_simulation.requested", {"run_id": str(t.run_id), "policies": 1}),
            ("policy_simulation.failed", {"error_code": "simulation_failed"}),
        ]

    with_run(tenants, scenario)


def test_the_worker_completes_a_simulation_or_says_why_not(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(t: Tenant) -> None:
        async def unreachable(*_: Any) -> None:  # noqa: ANN401
            raise WorkflowsUnavailable("not now")

        with monkeypatch.context() as patched:
            patched.setattr(routes, "start_simulation", unreachable)
            assert (await t.ask()).status_code == 503
        assert (await t.ask()).status_code == 409  # which starts the one that was left

        async with t.work.transaction(t.acme) as connection:
            query = "SELECT id FROM inventory.policy_simulations"
            left = str((await connection.execute(text(query))).scalar_one())
        made = inventory.SimulationActivities(t.work, t.storage)
        client = await connect(load_settings())
        interceptors = [TenantGrantInterceptor(grants(), GrantRuns.in_postgres(t.work))]
        async with (
            Worker(
                client,
                task_queue=forecasting.FORECAST_TASK_QUEUE,
                workflows=[inventory.PolicySimulationWorkflow],
                activities=[made.fail],
                interceptors=interceptors,
            ),
            Worker(
                client,
                task_queue=forecasting.FORECAST_COMPUTE_QUEUE,
                activities=[made.run],
                interceptors=interceptors,
            ),
        ):
            done = await until(lambda: t.read(left), lambda one: one["status"] != "running")
            assert (done["status"], done["error_code"]) == ("completed", None)
            monkeypatch.setattr(simulation, "read_run_policies", too_large)
            lost = await t.asked()
            ended = await until(lambda: t.read(lost), lambda one: one["status"] != "running")
            assert (ended["status"], ended["error_code"]) == ("failed", "simulation_too_large")

    async def too_large(*_: Any) -> pa.Table:  # noqa: ANN401
        raise SimulationTooLarge("more than it takes")

    with_run(tenants, scenario)


def test_costs_are_read_as_of_a_time(migrated: str, tenants: list[TenantContext]) -> None:
    from horizon.modules.catalog import api as catalog  # noqa: PLC0415 - this test alone needs it

    async def scenario(t: Tenant) -> None:
        async with t.work.transaction(t.acme) as connection:
            now = (await connection.execute(text("SELECT clock_timestamp()"))).scalar_one()
        await committed_master_data(t.acme, b"sku,name,unit,status,cost\nA,Anvil,UN,active,9\n", MASTER)
        found = [
            (await catalog.read_unit_costs(t.work, t.acme, before=before)).to_pylist()
            for before in (now - timedelta(days=1), now, now + timedelta(days=1))
        ]
        assert found[:2] == [[], [{"item_code": "A", "unit_cost": 2.0}, {"item_code": "C", "unit_cost": 4.0}]]
        assert {row["item_code"]: row["unit_cost"] for row in found[2]}["A"] == 9.0

    with_run(tenants, scenario)


def test_another_tenant_sees_no_simulation(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(t: Tenant) -> None:
        globex = await new_tenant(tenants, "globex")
        await t.simulated()
        listed = await t.api.http.get(ROUTE, headers=t.api.caller(globex, VIEWER))
        assert (listed.status_code, listed.json()["items"]) == (200, [])
        for role in (API, WORKER):
            async with runtime(role) as (work, _), work.transaction(globex) as connection:
                seen = await connection.execute(text("SELECT count(*) FROM inventory.policy_simulations"))
                assert seen.scalar_one() == 0

    with_run(tenants, scenario)
