"""Purchase suggestions (issue #46), through the API, the worker and the stores: the plan of `test_plan_grid.py`, whose
every number is known, with levels and balances written by hand. Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import io
import json
import os
import uuid
from collections import defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import date, timedelta
from functools import partial
from math import ceil
from typing import Any

import httpx
import pyarrow.csv as pacsv
import pyarrow.parquet as pq
import pytest
from sqlalchemy.exc import DBAPIError
from temporalio.worker import Worker
from test_forecast_exports import downloaded, xlsx_rows
from test_forecast_runs import ACTOR, HORIZON
from test_ingestion import grants
from test_inventory_health import levels
from test_inventory_snapshots import committed as committed_stock
from test_master_data_commit import committed as committed_master
from test_plan_adjustments import Plan
from test_plan_grid import MEMBERS, UNPLACED, WEEKS, Grid, build
from test_run_inventory_policies import policy, store
from test_upload_routes import until

from horizon.core.canonical.contracts import Grain
from horizon.core.clickhouse import Serving
from horizon.core.http.errors import ServingBusy, WorkflowsUnavailable
from horizon.core.permissions import APPROVER, DEMAND_PLANNER, PLANNING_ADMIN, SUPPLY_PLANNER, TENANT_ADMIN, VIEWER
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.projection_queue import PROJECTION_TASK_QUEUE
from horizon.core.workflows.runs import GrantRuns
from horizon.modules.forecasting import api as forecasting
from horizon.modules.forecasting.workflows import export_activities
from horizon.modules.ingestion import api as ingestion
from horizon.modules.inventory import api as inventory
from horizon.modules.inventory.application import calculate as calculation
from horizon.modules.inventory.http import replenishment
from horizon.modules.inventory.infrastructure import recommendations_table
from horizon.modules.inventory.workflows import replenishment_starter

pytestmark = [pytest.mark.integration, pytest.mark.slow]

Run = Callable[[Callable[["Shop"], Awaitable[None]]], None]
ITEMS, PLACES = [*MEMBERS["product"], UNPLACED], MEMBERS["location"]
FIRST = WEEKS[0]
TODAY = FIRST + timedelta(days=10)
BALANCE = FIRST + timedelta(days=8)
LEAD, REVIEW = 14, 7  # of `levels`
STOCK = ingestion.ColumnMapping(
    dataset="inventory_snapshot",
    columns={
        **{"item_code": "sku", "location_code": "branch", "snapshot_date": "day", "on_hand": "qty"},
        **{"in_transit": "transit", "allocated": "allocated", "blocked": "blocked", "on_order": "ordered"},
    },
    grain=Grain(frozenset({"item_code", "location_code"}), "day"),
)
SUPPLY = ingestion.ColumnMapping(
    dataset="item_locations",
    columns={
        **{"item_code": "sku", "location_code": "site"},
        **{"minimum_order_quantity": "minimum", "lot_multiple": "lot"},
    },
)
PLENTY = "100000,,,,0"
ENVIRONMENT: dict[str, str] = {}  # what names the databases of this file


class Shop:
    """The grid, a published plan of it, and what a calculation needs."""

    def __init__(self, grid: Grid, plan: Plan, run_id: uuid.UUID) -> None:
        self.grid, self.plan, self.run_id = grid, plan, run_id
        self.serving = Serving(grid.serving.clickhouse, grid.serving.identities)

    async def ask(self, method: str, path: str, *roles: str, **options: Any) -> httpx.Response:  # noqa: ANN401
        return await self.grid.ask(method, path, *(roles or (SUPPLY_PLANNER,)), **options)

    async def stock(self, balances: dict[tuple[str, str], str], day: date = BALANCE) -> ingestion.InventorySnapshot:
        """On hand, in transit, allocated, blocked and on order of these; plenty of the others."""
        every = {(item, place): PLENTY for item in ITEMS for place in PLACES} | balances
        lines = [f"{item},{place},{day},{amounts}" for (item, place), amounts in every.items() if amounts]
        head = "sku,branch,day,qty,transit,allocated,blocked,ordered"
        snapshot = await committed_stock(self.grid.acme, ("\n".join([head, *lines]) + "\n").encode(), STOCK)
        s = self.grid.serving
        await ingestion.load_balances(self.grid.storage, s.clickhouse, s.identities, self.grid.acme, snapshot)
        return snapshot

    async def supply(self, *lines: str) -> None:
        await committed_master(self.grid.acme, "\n".join(["sku,site,minimum,lot", *lines, ""]).encode(), SUPPLY)

    async def requested(self) -> str:
        made = await self.ask("POST", "/replenishment-calculations", json={"plan_version_id": self.plan.id})
        assert made.status_code == 202, made.text
        found: str = made.json()["id"]
        return found

    async def work(self, id_: str, today: date = TODAY) -> None:
        g = self.grid
        await calculation.calculate(g.work, self.serving, g.acme, uuid.UUID(id_), today=today, actor=ACTOR)

    async def calculated(self, today: date = TODAY) -> dict[str, Any]:
        id_ = await self.requested()
        await self.work(id_, today)
        found: dict[str, Any] = (await self.ask("GET", f"/replenishment-calculations/{id_}")).json()
        assert found["status"] == "completed", found
        return found

    async def listed(self, state: str = "proposed", **params: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        found, cursor = [], None
        while True:
            more = {"cursor": cursor} if cursor else {}
            answer = await self.ask("GET", "/recommendations", VIEWER, params={"state": state, **params, **more})
            assert answer.status_code == 200, answer.text
            found += answer.json()["items"]
            cursor = answer.json()["next_cursor"]
            if cursor is None:
                return found

    async def decide(self, how: str, *rows: dict[str, Any], **more: Any) -> httpx.Response:  # noqa: ANN401
        seen = [{"id": row["id"], "revision": row["revision"]} for row in rows]
        return await self.ask("POST", f"/recommendations:{how}", json={"recommendations": seen, **more})

    async def release(self, **options: Any) -> httpx.Response:  # noqa: ANN401
        return await self.ask("POST", "/purchase-releases", json={}, **options)

    async def events(self, target: str) -> list[tuple[str, dict[str, Any]]]:
        rows = await self.grid.admin.fetch(
            "SELECT action, details FROM audit.events WHERE target_id = $1 ORDER BY occurred_at, id", target
        )
        return [(row["action"], json.loads(row["details"])) for row in rows]

    def demand(self, item: str, place: str, first: date, days: int) -> float:
        """The plan's, day by day."""
        weekly = defaultdict(float)
        for row in self.grid.rows:
            if (row["item_code"], row["location_code"]) == (item, place):
                weekly[row["lag"] - 1] += row["forecast"] * 2  # the plan is twice the forecast
        average = sum(weekly.values()) / (7 * HORIZON)
        total = 0.0
        for day in range(days):
            week = ((first - FIRST).days + day) // 7
            total += weekly[week] / 7 if week < HORIZON else average
        return total


async def opened_shop(stack: Any, opened: AsyncExitStack[Any]) -> Shop:  # noqa: ANN401 - conftest's FileStack
    g = await build(stack, opened)
    g.api.app.state.rate_limiter = None  # one caller makes every request of this file
    run_id = uuid.UUID((await g.ask("GET", f"/plan-versions/{g.version}")).json()["run_id"])
    rows = [levels(item, place) for item in ITEMS for place in PLACES if (item, place) != ("I7", "L2")]
    await store(g.storage, g.acme, run_id, *rows, policy("I7", "L2"))
    s = g.serving
    await forecasting.project_run(g.work, g.storage, s.clickhouse, s.identities, g.acme, run_id)
    return Shop(g, await published(g), run_id)


async def published(g: Grid) -> Plan:
    """A new plan of the grid's run: twice its forecast."""
    plan = await Plan.new(g)
    await plan.edit("scale", 2)
    for move, role in (("submit", DEMAND_PLANNER), ("publish", APPROVER)):
        headers = g.api.caller(g.acme, (role,)) | {"If-Match": "*"}
        moved = await g.api.http.post(f"/v1/plan-versions/{plan.id}:{move}", headers=headers)
        assert moved.status_code == 200, moved.text
    return plan


@pytest.fixture(scope="module")
def built(file_stack: Any) -> Iterator[Run]:  # noqa: ANN401
    with asyncio.Runner() as runner:
        opened = AsyncExitStack[Any]()
        try:
            made = runner.run(opened_shop(file_stack, opened))
            ENVIRONMENT.update({name: value for name, value in os.environ.items() if name.startswith("HORIZON_")})
            yield lambda scenario: runner.run(scenario(made))  # type: ignore[arg-type]
        finally:
            runner.run(opened.aclose())


@pytest.fixture
def shop(built: Run, file_stack: Any, monkeypatch: pytest.MonkeyPatch) -> Run:  # noqa: ANN401
    """The shop without suggestions. A test starts from the local defaults, and the helpers that commit a file load
    settings: they get those of this file's databases back, never the shared ones."""
    assert ENVIRONMENT["HORIZON_PG_DATABASE"] == file_stack.database != "horizon"
    for name, value in ENVIRONMENT.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(replenishment_starter, "START_SECONDS", 30)  # a busy machine is not what is tested

    async def empty(s: Shop) -> None:
        tables = "inventory.recommendations, inventory.purchase_releases, inventory.replenishment_calculations"
        # A snapshot keeps the days of the one before it: without this, a later day of another test would be the newest.
        await s.grid.admin.execute(
            f"TRUNCATE {tables} CASCADE; DELETE FROM ingestion.inventory_snapshot_files; "  # noqa: S608 - constants
            "DELETE FROM ingestion.inventory_snapshots"
        )
        serving = s.grid.serving
        await serving.clickhouse.execute(serving.admin, "TRUNCATE TABLE inventory_balance_snapshots")

    built(empty)
    return built


def test_the_proposals_are_those_worked_out_by_hand(shop: Run) -> None:
    low = {("I1", "L0"): "10,20,3,2,5", ("I2", "L1"): "0,,,,0", ("I3", "L2"): "200,,,,0"}

    async def scenario(s: Shop) -> None:
        await s.supply("I1,L0,5000,24", "I2,L1,,1000")
        await s.stock({**low, ("I4", "L0"): ""})
        made = await s.calculated()
        assert made["proposed"] == 3
        # 27 item-locations: the three, one without a balance, one without a lead time, and enough of the others.
        assert made["skipped"] == {"no_balance": 1, "no_lead_time": 1, "enough_stock": 22}
        assert (made["order_date"], made["balance_day"]) == (str(TODAY), str(BALANCE))

        found = {(row["item_code"], row["location_code"]): row for row in await s.listed()}
        assert set(found) == set(low)
        for (item, place), row in found.items():
            held = {"I1": 30, "I2": 0, "I3": 200}[item]
            position = held - s.demand(item, place, BALANCE, 2)
            over_both = s.demand(item, place, TODAY, LEAD + REVIEW)
            safety = 18 * min(over_both / 42, 3)  # `levels` expects 42 over both, and has 18 for safety
            assert row["position"] == pytest.approx(position, abs=1e-4)
            assert row["order_up_to"] == pytest.approx(over_both + safety, abs=1e-4)
            assert row["reorder_point"] == pytest.approx(s.demand(item, place, TODAY, LEAD) + safety, abs=1e-4)
            assert row["need"] == pytest.approx(over_both + safety - position, abs=1e-3)
            least, lot = {"I1": (5000, 24), "I2": (0, 1000), "I3": (0, 1)}[item]
            assert row["quantity"] == row["suggested_quantity"] == ceil(max(row["need"], least) / lot) * lot
            assert row["below_reorder_point"]
            assert row["expected_receipt"] == str(TODAY + timedelta(days=LEAD))
            assert (row["state"], row["revision"]) == ("proposed", 1)
        assert found["I2", "L1"]["stockout_on"] == str(TODAY)
        assert [row["revision"] for row in await s.listed(item_code="I1", limit=1)] == [1]
        paged = await s.listed(limit=1)
        assert [row["id"] for row in paged] == [row["id"] for row in await s.listed()]
        assert paged[-1]["stockout_on"] == max(row["stockout_on"] for row in paged)  # the most urgent first

    shop(scenario)


def test_each_decision_is_audited(shop: Run) -> None:
    async def scenario(s: Shop) -> None:
        await s.supply("I1,L0,48,24")
        await s.stock({("I1", "L0"): "0,,,,0", ("I2", "L0"): "0,,,,0"})
        made = await s.calculated()
        assert [action for action, _ in await s.events(made["id"])] == [
            "replenishment_calculation.requested",
            "replenishment_calculation.completed",
        ]
        first, second = sorted(await s.listed(), key=lambda row: row["item_code"])
        other = first["quantity"] + 24
        path = f"/recommendations/{first['id']}/quantity"
        for wrong in (24, other + 1):
            refused = await s.ask("PUT", path, json={"revision": 1, "quantity": wrong})
            assert (refused.status_code, refused.json()["code"]) == (422, "invalid_order_quantity")
        changed = await s.ask("PUT", path, json={"revision": 1, "quantity": other})
        assert changed.status_code == 200, changed.text
        row = changed.json()
        assert (row["quantity"], row["suggested_quantity"], row["revision"]) == (other, first["quantity"], 2)

        accepted = await s.decide("accept", row)
        assert accepted.status_code == 200, accepted.text
        (row,) = accepted.json()["recommendations"]
        assert (row["state"], row["quantity"]) == ("accepted", other)
        assert row["decided_by"]
        (row,) = (await s.decide("reopen", row)).json()["recommendations"]
        assert (row["state"], row["decided_by"]) == ("proposed", None)
        assert (await s.decide("reject", second)).status_code == 422  # without a reason
        (no,) = (await s.decide("reject", second, reason="budget")).json()["recommendations"]
        assert (no["state"], no["reason"]) == ("rejected", "budget")

        told = await s.events(first["id"])
        assert [action for action, _ in told] == [
            *("recommendation.changed", "recommendation.accepted", "recommendation.reopened"),
        ]
        assert [details["revision"] for _, details in told] == [2, 3, 4]
        ((action, details),) = await s.events(second["id"])
        assert (action, details["reason"]) == ("recommendation.rejected", "budget")

    shop(scenario)


def test_a_stale_revision_changes_nothing(shop: Run) -> None:
    async def scenario(s: Shop) -> None:
        await s.stock({("I1", "L0"): "0,,,,0", ("I2", "L0"): "0,,,,0"})
        await s.calculated()
        first, second = await s.listed()
        both = await asyncio.gather(s.decide("accept", first, second), s.decide("reject", first, reason="budget"))
        assert sorted(one.status_code for one in both) == [200, 409]
        for how, more in (("accept", {}), ("reject", {"reason": "other"})):
            stale = await s.decide(how, second, first, **more)
            assert (stale.status_code, stale.json()["code"]) == (409, "recommendation_changed")
        unknown = await s.decide("accept", {"id": str(uuid.uuid4()), "revision": 1})
        assert (unknown.status_code, unknown.json()["code"]) == (404, "recommendation_not_found")
        states = {state: len(await s.listed(state)) for state in ("proposed", "accepted", "rejected")}
        assert states in (
            {"proposed": 0, "accepted": 2, "rejected": 0},
            {"proposed": 1, "accepted": 0, "rejected": 1},
        )

    shop(scenario)


def test_a_refused_decision_names_what_changed(shop: Run) -> None:
    async def scenario(s: Shop) -> None:
        def named(refused: httpx.Response) -> list[dict[str, Any]]:
            assert (refused.status_code, refused.json()["code"]) == (409, "recommendation_changed"), refused.text
            found: list[dict[str, Any]] = refused.json()["recommendations"]
            return found

        async def buy(row: dict[str, Any], quantity: float) -> httpx.Response:
            body = {"revision": row["revision"], "quantity": quantity}
            return await s.ask("PUT", f"/recommendations/{row['id']}/quantity", json=body)

        await s.stock({(item, "L0"): "0,,,,0" for item in ("I1", "I2", "I3")})
        await s.calculated()
        first, second, third = await s.listed()
        bought = await buy(first, first["quantity"] * 2)  # whole lots, whatever master data a test before left
        assert bought.status_code == 200, bought.text
        changed = bought.json()
        rejected = (await s.decide("reject", second, reason="budget")).json()["recommendations"][0]
        # Both that changed, as they are now, and not the third, which did not.
        assert named(await s.decide("accept", first, second, third)) == [changed, rejected]
        assert named(await s.decide("reject", third, first, reason="other")) == [changed]
        assert named(await buy(first, first["quantity"] * 3)) == [changed]
        assert await s.listed() == [changed, third]  # nothing was written

        accepted = (await s.decide("accept", third)).json()["recommendations"][0]
        assert named(await s.decide("reopen", third)) == [accepted]
        seen = [{"id": third["id"], "revision": third["revision"]}]
        assert named(await s.ask("POST", "/purchase-releases", json={"recommendations": seen})) == [accepted]
        assert await s.listed("accepted") == [accepted]

        await s.calculated()
        assert named(await s.decide("accept", changed)) == [{**changed, "state": "expired"}]

    shop(scenario)


def test_only_a_supply_planner_decides(shop: Run) -> None:
    async def scenario(s: Shop) -> None:
        await s.stock({("I1", "L0"): "0,,,,0"})
        await s.calculated()
        (row,) = await s.listed()
        seen = {"recommendations": [{"id": row["id"], "revision": 1}]}
        asked: list[tuple[str, str, dict[str, Any]]] = [
            ("POST", "/replenishment-calculations", {"plan_version_id": s.plan.id}),
            ("POST", "/recommendations:accept", seen),
            ("POST", "/recommendations:reject", {**seen, "reason": "other"}),
            ("POST", "/recommendations:reopen", seen),
            ("PUT", f"/recommendations/{row['id']}/quantity", {"revision": 1, "quantity": 1}),
            ("POST", "/purchase-releases", {}),
        ]
        for role in (VIEWER, DEMAND_PLANNER, APPROVER, PLANNING_ADMIN, TENANT_ADMIN):
            for method, path, body in asked:
                assert (await s.ask(method, path, role, json=body)).status_code == 403, (role, path)
        assert (await s.listed())[0]["revision"] == 1

    shop(scenario)


def test_a_new_calculation_expires_the_old_proposals(shop: Run) -> None:
    async def scenario(s: Shop) -> None:
        await s.stock({("I1", "L0"): "0,,,,0", ("I2", "L0"): "0,,,,0"})
        first = await s.calculated()
        old = {row["item_code"]: row for row in await s.listed()}
        assert (await s.decide("accept", old["I1"])).status_code == 200
        second = await s.calculated()
        assert second["skipped"]["enough_stock"] == first["skipped"]["enough_stock"] + 1  # what was accepted counts
        (now,) = await s.listed()
        assert (now["item_code"], now["calculation_id"]) == ("I2", second["id"])
        (expired,) = await s.listed("expired")
        assert (expired["id"], expired["state"]) == (old["I2"]["id"], "expired")
        assert (await s.decide("accept", expired)).status_code == 409
        # One that is taken back is of the old calculation, so it expires, and the next one proposes it again.
        (accepted,) = await s.listed("accepted")
        (back,) = (await s.decide("reopen", accepted)).json()["recommendations"]
        assert back["state"] == "expired"
        third = await s.calculated()
        assert {row["item_code"] for row in await s.listed()} == {"I1", "I2"}
        kept = await s.grid.admin.fetch("SELECT DISTINCT calculation_id FROM inventory.recommendations")
        assert {str(row["calculation_id"]) for row in kept} == {second["id"], third["id"]}

    shop(scenario)


def test_what_is_accepted_during_a_calculation_is_not_proposed_again(
    shop: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(s: Shop) -> None:
        await s.stock({("I1", "L0"): "0,,,,0", ("I2", "L0"): "0,,,,0"})
        await s.calculated()
        (row,) = await s.listed(item_code="I1")
        read = recommendations_table.ordered

        async def then_accepted(*args: Any) -> Any:  # noqa: ANN401
            found = await read(*args)
            if (await s.listed(item_code="I1"))[:1] == [row]:
                assert (await s.decide("accept", row)).status_code == 200
            return found

        with monkeypatch.context() as patched:
            patched.setattr(recommendations_table, "ordered", then_accepted)
            made = await s.calculated()
        assert (made["proposed"], made["skipped"]["ordered_recently"]) == (1, 1)
        assert [one["item_code"] for one in await s.listed()] == ["I2"]

    shop(scenario)


@pytest.mark.parametrize("told", ["0", ""], ids=["the file says what is on order", "it does not"])
def test_a_release_counts_until_the_balances_show_it(shop: Run, told: str) -> None:
    async def scenario(s: Shop) -> None:
        none = {("I1", "L0"): f"0,,,,{told}"}
        await s.stock(none)
        await s.calculated()
        (row,) = await s.listed()
        assert (await s.decide("accept", row)).status_code == 200
        assert (await s.release()).status_code == 201
        admin = s.grid.admin
        await admin.execute("SET session_replication_role = replica")  # a released one never changes
        await admin.execute(
            "UPDATE inventory.recommendations SET released_on = $1, counts_until = $2",
            *(TODAY, TODAY + timedelta(days=LEAD)),
        )
        await admin.execute("SET session_replication_role = origin")
        assert (await s.calculated())["proposed"] == 0

        later = TODAY + timedelta(days=1)
        await s.stock(none, later)
        # A later file that says what is on order, and not this, means that the ERP does not have it.
        assert (await s.calculated(later))["proposed"] == (1 if told else 0)
        receipt = TODAY + timedelta(days=LEAD)
        await s.stock(none, receipt)
        assert (await s.calculated(receipt))["proposed"] == 1  # received by then, and used

    shop(scenario)


@asynccontextmanager
async def working(s: Shop) -> AsyncIterator[None]:
    """Workers of the calculations and of the exports."""
    g = s.grid
    made = inventory.ReplenishmentActivities(g.work, s.serving)
    lines = partial(inventory.read_release_rows, g.work)
    exports = export_activities.ExportActivities(g.work, g.storage, None, lines)
    interceptors = [TenantGrantInterceptor(grants(), GrantRuns.in_postgres(g.work))]
    async with (
        Worker(
            g.temporal,
            task_queue=PROJECTION_TASK_QUEUE,
            workflows=[inventory.ReplenishmentWorkflow],
            activities=[made.calculate, made.fail],
            interceptors=interceptors,
        ),
        Worker(
            g.temporal,
            task_queue=forecasting.EXPORT_TASK_QUEUE,
            workflows=list(forecasting.EXPORT_WORKFLOWS),
            activities=[exports.make, exports.finish],
            interceptors=interceptors,
        ),
    ):
        yield


def test_a_calculation_that_cannot_be_made_says_why(shop: Run) -> None:
    async def scenario(s: Shop) -> None:
        await s.stock({("I1", "L0"): "0,,,,0"}, FIRST + timedelta(days=40))
        async with working(s):
            id_ = await s.requested()

            async def read() -> dict[str, Any]:
                found: dict[str, Any] = (await s.ask("GET", f"/replenishment-calculations/{id_}")).json()
                return found

            ended = await until(read, lambda body: body["status"] != "running")
        assert (ended["status"], ended["error_code"]) == ("failed", "inventory_balances_old")  # the worker's day is now
        assert (await s.events(id_))[-1] == (
            "replenishment_calculation.failed",
            {"error_code": "inventory_balances_old"},
        )
        assert await s.listed() == []

    shop(scenario)


def test_a_calculation_whose_start_was_lost_is_started_by_the_next_request(
    shop: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(s: Shop) -> None:
        async def unreachable(*_: Any, **__: Any) -> None:  # noqa: ANN401
            raise WorkflowsUnavailable("not now")

        asked = {"json": {"plan_version_id": s.plan.id}}
        with monkeypatch.context() as patched:
            patched.setattr(replenishment, "start_replenishment", unreachable)
            assert (await s.ask("POST", "/replenishment-calculations", **asked)).status_code == 503
        (left,) = (await s.ask("GET", "/replenishment-calculations")).json()["items"]
        assert left["status"] == "running"
        async with working(s):
            assert (await s.ask("POST", "/replenishment-calculations", **asked)).status_code == 409

            async def read() -> dict[str, Any]:
                found: dict[str, Any] = (await s.ask("GET", f"/replenishment-calculations/{left['id']}")).json()
                return found

            ended = await until(read, lambda body: body["status"] != "running")
        assert ended["error_code"] == "inventory_balances_missing"  # it ran: this test sent none

    shop(scenario)


def test_one_calculation_runs_at_a_time_and_only_on_a_published_plan(shop: Run) -> None:
    async def scenario(s: Shop) -> None:
        id_ = await s.requested()
        busy = await s.ask("POST", "/replenishment-calculations", json={"plan_version_id": s.plan.id})
        assert (busy.status_code, busy.json()["code"]) == (409, "calculation_running")
        await calculation.fail(s.grid.work, s.grid.acme, uuid.UUID(id_), "calculation_failed", actor=ACTOR)
        draft = await s.ask("POST", "/replenishment-calculations", json={"plan_version_id": s.grid.version})
        assert (draft.status_code, draft.json()["code"]) == (409, "plan_version_wrong_state")
        unknown = await s.ask("POST", "/replenishment-calculations", json={"plan_version_id": str(uuid.uuid4())})
        assert unknown.status_code == 404
        listed = (await s.ask("GET", "/replenishment-calculations", VIEWER)).json()["items"]
        assert [(one["id"], one["status"]) for one in listed] == [(id_, "failed")]

    shop(scenario)


def test_a_calculation_that_stopped_half_way_starts_again(shop: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario(s: Shop) -> None:
        await s.stock({("I1", "L0"): "0,,,,0", ("I2", "L0"): "0,,,,0"})
        id_ = await s.requested()

        async def stops(*_: Any, **__: Any) -> bool:  # noqa: ANN401
            raise RuntimeError("the worker stopped")

        with monkeypatch.context() as patched:
            patched.setattr(recommendations_table, "end_calculation", stops)
            with pytest.raises(RuntimeError):
                await s.work(id_)
        assert await s.listed() == []
        await s.work(id_)
        assert len(await s.listed()) == 2
        await s.work(id_)  # it has ended
        assert len(await s.listed()) == 2

    shop(scenario)


def test_an_attempt_that_was_given_up_writes_no_more(shop: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    """Its worker lost touch with Temporal, and not with the database."""

    async def scenario(s: Shop) -> None:
        await s.stock({("I1", "L0"): "0,,,,0", ("I2", "L0"): "0,,,,0"})
        id_ = await s.requested()
        read, waits, goes_on = recommendations_table.ordered, asyncio.Event(), asyncio.Event()

        async def slow(*args: Any) -> Any:  # noqa: ANN401
            found = await read(*args)
            if not waits.is_set():
                waits.set()
                await goes_on.wait()
            return found

        monkeypatch.setattr(recommendations_table, "ordered", slow)
        first = asyncio.create_task(s.work(id_))
        await waits.wait()
        await s.work(id_)
        rows = await s.listed()
        assert len(rows) == 2
        goes_on.set()
        await first
        assert await s.listed() == rows
        assert [action for action, _ in await s.events(id_)].count("replenishment_calculation.completed") == 1

    shop(scenario)


def test_a_purchase_taken_back_during_a_calculation_is_calculated_again(
    shop: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(s: Shop) -> None:
        await s.stock({("I1", "L0"): "0,,,,0"})
        await s.calculated()
        (row,) = await s.listed()
        (row,) = (await s.decide("accept", row)).json()["recommendations"]
        id_, read = await s.requested(), recommendations_table.ordered

        async def then_reopened(*args: Any) -> Any:  # noqa: ANN401
            found = await read(*args)
            assert (await s.decide("reopen", row)).status_code == 200
            return found

        with monkeypatch.context() as patched:
            patched.setattr(recommendations_table, "ordered", then_reopened)
            with pytest.raises(ServingBusy):  # Temporal asks again
                await s.work(id_)
        await s.work(id_)
        assert [one["item_code"] for one in await s.listed()] == ["I1"]

    shop(scenario)


# ---- releases ---------------------------------------------------------------------------------------------- #


async def accepted(s: Shop, *items: str) -> list[dict[str, Any]]:
    await s.stock({(item, "L0"): "0,,,,0" for item in items})
    await s.calculated()
    rows = await s.listed()
    assert (await s.decide("accept", *rows)).status_code == 200
    return rows


async def lines(s: Shop, release: str, **options: Any) -> list[dict[str, Any]]:  # noqa: ANN401
    answer = await s.ask("GET", f"/purchase-releases/{release}/lines", VIEWER, **options)
    assert answer.status_code == 200, answer.text
    found: list[dict[str, Any]] = answer.json()["items"]
    return found


def test_a_release_is_exported_once(shop: Run) -> None:
    async def scenario(s: Shop) -> None:
        rows = await accepted(s, "I1", "I2", "I3")
        key = {"Idempotency-Key": str(uuid.uuid4())}
        headers = s.grid.api.caller(s.grid.acme, (SUPPLY_PLANNER,)) | key
        answers = [
            await s.grid.api.http.post("/v1/purchase-releases", headers=headers, json={}) for _ in range(2)
        ]  # the answer to the first was lost
        assert [one.status_code for one in answers] == [201, 201]
        made = answers[0].json()
        assert answers[1].json() == made
        assert (made["lines"], made["left"]) == (3, 0)
        nothing = await s.release()
        assert (nothing.status_code, nothing.json()["code"]) == (409, "nothing_to_release")

        found = await lines(s, made["id"])
        assert {line["suggestion_id"] for line in found} == {row["id"] for row in rows}
        assert {line["quantity"] for line in found} == {row["quantity"] for row in rows}
        exported = await s.listed("exported")
        assert {row["release_id"] for row in exported} == {made["id"]}
        for how in ("accept", "reopen"):
            assert (await s.decide(how, exported[0])).status_code == 409
        with pytest.raises(DBAPIError):  # and the database refuses it too
            async with s.grid.api.app.state.unit_of_work.transaction(s.grid.acme) as connection:
                await recommendations_table.change(connection, [uuid.UUID(exported[0]["id"])], quantity=1.0)
        assert [action for action, _ in await s.events(made["id"])] == ["purchase_release.created"]
        assert (await s.ask("GET", "/purchase-releases", VIEWER)).json()["items"][0]["id"] == made["id"]

    shop(scenario)


def test_two_releases_at_once_share_nothing(shop: Run) -> None:
    async def scenario(s: Shop) -> None:
        rows = await accepted(s, "I1", "I2", "I3")
        seen = [{"id": row["id"], "revision": 2} for row in rows]
        some = s.ask("POST", "/purchase-releases", json={"recommendations": seen[:2]})
        answers = await asyncio.gather(some, s.release(), s.release())
        made = [one.json() for one in answers if one.status_code == 201]
        assert made
        assert {one.status_code for one in answers} == {201, 409}
        sent = [line["suggestion_id"] for one in made for line in await lines(s, one["id"])]
        assert sorted(sent) == sorted(row["id"] for row in rows)

    shop(scenario)


def test_the_file_has_the_lines_of_the_release(shop: Run) -> None:
    async def scenario(s: Shop) -> None:
        await accepted(s, "I1", "I2", "I3")
        made = (await s.release()).json()["id"]
        wanted = await lines(s, made)
        path = f"/purchase-releases/{made}/exports"
        async with working(s):
            for fmt in ("csv", "xlsx", "parquet"):
                asked = await s.ask("POST", path, VIEWER, json={"format": fmt})
                assert asked.status_code == 202, asked.text
                again = await s.ask("POST", path, VIEWER, json={"format": fmt})
                export = asked.json()["id"]
                assert again.json()["id"] == export

                async def read(export: str = export) -> dict[str, Any]:
                    found: dict[str, Any] = (await s.ask("GET", f"/exports/{export}")).json()
                    return found

                ended = await until(read, lambda body: body["status"] != "queued")
                assert (ended["status"], ended["kind"], ended["rows"]) == ("ready", "release", 3), ended
                assert (ended["release_id"], ended["run_id"]) == (made, None)
                body = await downloaded(s.grid.api, s.grid.acme, export)
                if fmt == "xlsx":
                    rows = xlsx_rows(body)
                else:
                    reader = pacsv.read_csv if fmt == "csv" else pq.read_table
                    rows = reader(io.BytesIO(body)).to_pylist()
                told = [{name: str(value) for name, value in row.items()} for row in rows]
                assert [float(row.pop("quantity")) for row in told] == [line["quantity"] for line in wanted]
                assert told == [{k: str(v) for k, v in line.items() if k != "quantity"} for line in wanted]

    shop(scenario)


def test_another_tenant_sees_and_changes_none_of_it(shop: Run) -> None:
    async def scenario(s: Shop) -> None:
        rows = await accepted(s, "I1", "I2")
        made = (await s.ask("GET", "/replenishment-calculations")).json()["items"][0]["id"]
        released = (await s.ask("POST", "/purchase-releases", json={"recommendations": [_seen(rows[0])]})).json()["id"]
        other = {"tenant": s.grid.other}
        for path in ("/recommendations?state=accepted", "/replenishment-calculations", "/purchase-releases"):
            assert (await s.ask("GET", path, **other)).json()["items"] == []
        for path in (
            f"/replenishment-calculations/{made}",
            f"/purchase-releases/{released}",
            f"/purchase-releases/{released}/lines",
        ):
            assert (await s.ask("GET", path, **other)).status_code == 404
        export = await s.ask("POST", f"/purchase-releases/{released}/exports", json={"format": "csv"}, **other)
        assert export.status_code == 404
        body = {"recommendations": [_seen(rows[1])]}
        assert (await s.ask("POST", "/recommendations:reopen", json=body, **other)).status_code == 404
        assert (await s.release(**other)).status_code == 409
        plan = await s.ask("POST", "/replenishment-calculations", json={"plan_version_id": s.plan.id}, **other)
        assert plan.status_code == 404
        assert len(await s.listed("accepted")) == 1

    shop(scenario)


def _seen(row: dict[str, Any]) -> dict[str, Any]:
    return {"id": row["id"], "revision": 2}  # accepted since
