"""What a supplier gets (issue #145): copies of a published plan whose every number is known (`test_plan_grid.py`,
edited as in `test_plan_adjustments.py`), asked for and sent through the API, written by the worker's code and read as
the portal reads. Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import Awaitable, Callable, Iterator
from contextlib import AsyncExitStack
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from console_support import work_as
from local_database import connect_as
from supplier_attacks import Work
from supplier_support import portal, refused
from temporalio.worker import Worker
from test_forecast_runs import HORIZON
from test_ingestion import grants
from test_plan_adjustments import Plan
from test_plan_grid import UNPLACED, WEEKS, Grid, build, series

from horizon.core.clickhouse import Serving
from horizon.core.clickhouse_loads import ProjectionMismatch
from horizon.core.db_roles import API
from horizon.core.permissions import APPROVER, DEMAND_PLANNER, SUPPLY_PLANNER, VIEWER
from horizon.core.workflows.conventions import workflow_id
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.projection_queue import PROJECTION_TASK_QUEUE
from horizon.core.workflows.runs import GrantRuns, StartedRuns
from horizon.modules.audit.api import Actor
from horizon.modules.planning.domain import edits
from horizon.modules.suppliers import api as suppliers
from horizon.modules.suppliers.application.prepare import give_up, prepare_next
from horizon.modules.suppliers.workflows.activities import CopyActivities

pytestmark = [pytest.mark.integration, pytest.mark.slow]

SYSTEM = Actor.system("t-synthetic:supplier-copies:all")
ENVIRONMENT: dict[str, str] = {}  # what names the databases of this file
Lines = dict[tuple[str, str | None], list[float]]


@dataclass
class Shop:
    grid: Grid
    plan: Plan  # published
    sql: Work
    made: CopyActivities = field(init=False)

    def __post_init__(self) -> None:
        serving = Serving(self.grid.serving.clickhouse, self.grid.serving.identities)
        self.made = CopyActivities(self.grid.work, serving)

    async def ask(self, method: str, path: str, *roles: str, **options: Any) -> httpx.Response:  # noqa: ANN401
        return await self.grid.ask(method, path, *(roles or (SUPPLY_PLANNER,)), **options)

    async def publish(self, plan: Plan) -> None:
        for move, role in (("submit", DEMAND_PLANNER), ("publish", APPROVER)):
            headers = self.grid.api.caller(self.grid.acme, (role,)) | {"If-Match": "*"}
            moved = await self.grid.api.http.post(f"/v1/plan-versions/{plan.id}:{move}", headers=headers)
            assert moved.status_code == 200, moved.text
        self.plan = plan

    async def reader(self) -> tuple[uuid.UUID, str]:
        """A supplier and the account of somebody who reads for it."""
        tenant, person = self.grid.acme.tenant_id, str(uuid.uuid4())
        supplier = await self.sql.supplier(tenant)
        await self.sql.invite(tenant, supplier, person)
        await self.sql.accept(tenant, person)
        return supplier, person

    async def share(self, supplier: uuid.UUID, *items: str, **terms: Any) -> str:  # noqa: ANN401
        made = await self.ask("POST", "/supplier-shares", json={"supplier_id": str(supplier), **body(*items, **terms)})
        assert made.status_code == 201, made.text
        return str(made.json()["id"])

    async def prepare(self, *shares: str) -> list[str]:
        """The copies' ids, asked for and written."""
        asked = await self.ask("POST", "/supplier-copies", json={"share_ids": shares})
        assert asked.status_code == 202, asked.text
        while await prepare_next(self.grid.work, self.grid.acme, self.made._read, actor=SYSTEM):
            pass
        return [each["id"] for each in asked.json()["copies"]]

    async def send(self, *copies: str) -> httpx.Response:
        return await self.ask("POST", "/supplier-copies:send", json={"copy_ids": copies})

    async def sent(self, share: str) -> str:
        [copy] = await self.prepare(share)
        answer = await self.send(copy)
        assert answer.status_code == 200, answer.text
        return copy

    async def copy(self, id_: str) -> dict[str, Any]:
        found: dict[str, Any] = (await self.ask("GET", f"/supplier-copies/{id_}", VIEWER)).json()
        return found

    async def shown(self, id_: str) -> Lines:
        """What the planner sees of a copy."""
        page = (await self.ask("GET", f"/supplier-copies/{id_}/lines", params={"limit": 100})).json()
        assert page["next_cursor"] is None
        return {(row["item_code"], row["location_code"]): row["quantities"] for row in page["items"]}

    async def read(self, person: str) -> dict[str, Lines]:
        """What the supplier's person reads, by copy."""
        async with portal() as work:
            found = {}
            for copy in await suppliers.portal.copies(work, self.grid.acme, person):
                lines, more = await suppliers.portal.lines(work, self.grid.acme, person, copy.id, after=0, limit=200)
                assert not more
                found[str(copy.id)] = {(row.item_code, row.location_code): list(row.quantities) for row in lines}
        return found

    def expected(self, items: set[str], locations: set[str] | None, periods: int, *, by_location: bool) -> Lines:
        found: Lines = {}
        for keys, numbers in zip(series(), self.plan.numbers, strict=True):
            item, place = keys["product"], keys["location"]
            if item in items and (locations is None or place in locations):
                row = found.setdefault((item, place if by_location else None), [0.0] * periods)
                for week in range(periods):
                    row[week] += numbers[week]
        return found


def body(*items: str, **terms: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"name": "Synthetic share", "items": [{"item_code": item} for item in items], "periods": 4, **terms}


def same(found: Lines, wanted: Lines) -> None:
    assert set(found) == set(wanted) and wanted
    for key, row in wanted.items():
        assert found[key] == pytest.approx(row, abs=1e-5), key


Run = Callable[[Callable[[Shop], Awaitable[None]]], None]


@pytest.fixture(scope="module")
def built(file_stack: Any) -> Iterator[Run]:  # noqa: ANN401
    async def opened_shop(opened: AsyncExitStack[Any]) -> Shop:
        grid = await build(file_stack, opened)
        grid.api.app.state.rate_limiter = None  # one caller makes every request of this file
        plan = await Plan.new(grid)
        await plan.edit("scale", 2)
        shop = Shop(grid, plan, Work(connect_as, file_stack.database))
        await shop.publish(plan)
        return shop

    with asyncio.Runner() as runner:
        opened = AsyncExitStack[Any]()
        try:
            made = runner.run(opened_shop(opened))
            ENVIRONMENT.update({name: value for name, value in os.environ.items() if name.startswith("HORIZON_")})
            yield lambda scenario: runner.run(scenario(made))  # type: ignore[arg-type]
        finally:
            runner.run(opened.aclose())


@pytest.fixture
def shop(built: Run, file_stack: Any, monkeypatch: pytest.MonkeyPatch) -> Run:  # noqa: ANN401
    """A test starts from the local defaults, and the portal's side loads settings: it gets this file's back."""
    assert ENVIRONMENT["HORIZON_PG_DATABASE"] == file_stack.database != "horizon"
    for name, value in ENVIRONMENT.items():
        monkeypatch.setenv(name, value)
    return built


def test_a_copy_has_the_numbers_of_the_grid(shop: Run) -> None:
    async def scenario(s: Shop) -> None:
        supplier, person = await s.reader()
        items = {"I1", "I5", UNPLACED}
        terms = {"items": [{"item_code": "I1", "own_code": "OWN-1"}, {"item_code": "I5"}, {"item_code": UNPLACED}]}
        share = await s.share(supplier, **terms, periods=HORIZON)
        terms["items"].append({"item_code": "GONE"})
        whole = await s.share(supplier, **terms, periods=52)
        [first, longer] = await s.prepare(share, whole)

        copy = await s.copy(first)
        assert (copy["status"], copy["lines"], copy["missing"]) == ("ready", 3, [])
        assert copy["periods"] == [week.isoformat() for week in WEEKS]
        assert copy["until"] == (WEEKS[-1] + timedelta(weeks=1)).isoformat()
        assert copy["plan_version_id"] == s.plan.id
        expected = s.expected(items, None, HORIZON, by_location=False)
        same(await s.shown(first), expected)
        in_grid = await s.plan.consensus("product", 1)
        for (item, _), row in expected.items():
            assert row == pytest.approx(in_grid[item], abs=1e-5)

        # An item that the plan does not have is named to the planner, and a plan that is shorter stays shorter.
        copy = await s.copy(longer)
        assert (copy["lines"], copy["missing"], len(copy["periods"])) == (3, ["GONE"], HORIZON)

        rows = (await s.ask("GET", f"/supplier-copies/{first}/lines")).json()["items"]
        assert [row["place"] for row in rows] == [1, 2, 3]
        by_item = {row["item_code"]: row for row in rows}
        named = {name: by_item["I1"][name] for name in ("own_code", "description", "unit", "location_name")}
        assert named == {"own_code": "OWN-1", "description": "Item", "unit": "UN", "location_name": None}
        assert by_item[UNPLACED]["description"] is None

        assert (await s.send(first)).status_code == 200
        same((await s.read(person))[first], expected)  # what the planner saw

    shop(scenario)


def test_locations_are_added_up_unless_shared(shop: Run) -> None:
    async def scenario(s: Shop) -> None:
        supplier, _ = await s.reader()
        places = ["L0", "L2"]
        added = await s.share(supplier, "I1", "I2", locations=places)
        apart = await s.share(supplier, "I1", "I2", locations=places, by_location=True)
        [one, other] = await s.prepare(added, apart)
        same(await s.shown(one), s.expected({"I1", "I2"}, set(places), 4, by_location=False))
        same(await s.shown(other), s.expected({"I1", "I2"}, set(places), 4, by_location=True))
        rows = (await s.ask("GET", f"/supplier-copies/{other}/lines")).json()["items"]
        assert [(row["item_code"], row["location_code"]) for row in rows] == [
            (item, place) for item in ("I1", "I2") for place in places
        ]
        assert {row["location_name"] for row in rows} == {"Place"}

    shop(scenario)


def test_nothing_is_visible_before_it_is_sent(shop: Run) -> None:
    async def scenario(s: Shop) -> None:
        supplier, person = await s.reader()
        share = await s.share(supplier, "I1")
        first = await s.sent(share)
        assert set(await s.read(person)) == {first}
        [second] = await s.prepare(share)
        assert set(await s.read(person)) == {first}
        assert (await s.copy(second))["openings"] == 0
        assert (await s.send(second)).status_code == 200
        assert set(await s.read(person)) == {second}  # one of each share
        assert (await s.copy(first))["status"] == "replaced"
        refused(await s.send(second), 409, "supplier_copy_wrong_state")

        async with portal() as work:
            for _ in range(2):
                assert await suppliers.portal.mark_opened(work, s.grid.acme, person, uuid.UUID(second))
            assert not await suppliers.portal.mark_opened(work, s.grid.acme, person, uuid.UUID(first))
        assert (await s.copy(second))["openings"] == 1
        assert (await s.ask("POST", f"/supplier-copies/{second}:withdraw")).json()["status"] == "withdrawn"
        assert await s.read(person) == {}
        assert same_actions(await actions(s, second), "requested", "sent", "opened", "withdrawn")

    shop(scenario)


async def actions(s: Shop, copy: str) -> list[str]:
    rows = await s.grid.admin.fetch(
        "SELECT action FROM audit.events WHERE target_id = $1 ORDER BY occurred_at, id", copy
    )
    return [row["action"] for row in rows]


def same_actions(found: list[str], *steps: str) -> bool:
    return found == [f"supplier_copy.{step}" for step in steps]


def test_all_or_none_are_sent(shop: Run) -> None:
    async def scenario(s: Shop) -> None:
        supplier, person = await s.reader()
        [one, other] = await s.prepare(await s.share(supplier, "I1"), await s.share(supplier, "I2"))
        assert (await s.ask("POST", f"/supplier-copies/{other}:withdraw")).status_code == 200
        refused(await s.send(one, other), 409, "supplier_copy_wrong_state")
        refused(await s.send(one, str(uuid.uuid4())), 404, "supplier_copy_not_found")
        assert await s.read(person) == {}

    shop(scenario)


def test_ending_a_share_withdraws_its_copies(shop: Run) -> None:
    async def scenario(s: Shop) -> None:
        supplier, person = await s.reader()
        share, kept = await s.share(supplier, "I1"), await s.share(supplier, "I2")
        first, stays = await s.sent(share), await s.sent(kept)
        [second] = await s.prepare(share)
        assert (await s.ask("POST", f"/supplier-shares/{share}:end")).status_code == 204
        assert set(await s.read(person)) == {stays}
        assert [(await s.copy(each))["status"] for each in (first, second)] == ["withdrawn"] * 2
        refused(await s.send(second), 409, "supplier_copy_wrong_state")
        refused(await s.ask("POST", "/supplier-copies", json={"share_ids": [share]}), 404, "supplier_share_not_found")

    shop(scenario)


def test_an_end_and_a_sending_at_once_wait_for_each_other(shop: Run) -> None:
    """Either order leaves nothing readable, and neither fails with a deadlock."""

    async def scenario(s: Shop) -> None:
        for _ in range(4):
            supplier, person = await s.reader()
            share = await s.share(supplier, "I1")
            [copy] = await s.prepare(share)
            end = s.ask("POST", f"/supplier-shares/{share}:end")
            sent, ended = await asyncio.gather(s.send(copy), end)
            assert ended.status_code == 204, ended.text
            assert sent.status_code in (200, 409), sent.text
            assert await s.read(person) == {}
            assert (await s.copy(copy))["status"] == "withdrawn"

    shop(scenario)


def test_a_share_says_what_it_is_and_who_may_change_it(shop: Run) -> None:
    async def scenario(s: Shop) -> None:
        supplier, _ = await s.reader()
        share = await s.share(supplier, "I1", name="Weekly")
        read = await s.ask("GET", f"/supplier-shares/{share}", VIEWER)
        assert (read.headers["etag"], read.json()["revision"], read.json()["lines"]) == ('"1"', 1, 1)
        assert read.json()["items"] == [{"item_code": "I1", "own_code": None}]
        [copy] = await s.prepare(share)

        async def put(terms: dict[str, Any], tag: str = '"1"', *roles: str) -> httpx.Response:
            headers = s.grid.api.caller(s.grid.acme, roles or (SUPPLY_PLANNER,)) | {"If-Match": tag}
            return await s.grid.api.http.put(f"/v1/supplier-shares/{share}", headers=headers, json=terms)

        assert (await put(body("I2"), '"1"', "tenant-admin")).status_code == 403
        changed = await put(body("I1", "I2"))
        assert (changed.status_code, changed.json()["revision"]) == (200, 2)
        assert (await put(body("I3"))).status_code == 412
        refused(await s.send(copy), 409, "supplier_copy_outdated")  # it says what the share said before

        for wrong in (
            body("I1", "I1"),
            body("I1", by_location=True),
            body("I1", locations=["L0", "L0"]),
            body(*(f"X{n}" for n in range(51)), locations=[f"P{n}" for n in range(100)], by_location=True),
        ):
            refused(await put(wrong, '"2"'), 422, "invalid_supplier_share")

    shop(scenario)


def test_the_limits_of_shares_hold(shop: Run) -> None:
    async def scenario(s: Shop) -> None:
        supplier, _ = await s.reader()
        for _ in range(5):
            last = await s.share(supplier, "I1")
        sixth = {"supplier_id": str(supplier), **body("I1")}
        refused(await s.ask("POST", "/supplier-shares", json=sixth), 409, "supplier_limit_reached")
        assert (await s.ask("POST", f"/supplier-shares/{last}:end")).status_code == 204
        tenant = s.grid.acme.tenant_id
        many = (
            "INSERT INTO suppliers.shares (tenant_id, id, supplier_id, name, scope, by_location, periods, lines, "
            "created_by) SELECT $1, gen_random_uuid(), $2, 'Synthetic', 'default', false, 4, 5000, 'x' "
            "FROM generate_series(1, 20)"
        )
        other = await s.sql.supplier(tenant)
        await s.sql.run(API, tenant, many, tenant, other)
        refused(await s.ask("POST", "/supplier-shares", json=sixth), 409, "supplier_limit_reached")
        await s.sql.admin("UPDATE suppliers.shares SET ended_by = 'x', ended_at = now() WHERE supplier_id = $1", other)

    shop(scenario)


def test_a_failed_read_leaves_no_copy_with_less(shop: Run) -> None:
    async def scenario(s: Shop) -> None:
        supplier, _ = await s.reader()
        share = await s.share(supplier, "I1", "I2")
        asked = await s.ask("POST", "/supplier-copies", json={"share_ids": [share]})
        copy = asked.json()["copies"][0]["id"]

        async def broken(*of: Any) -> Any:  # noqa: ANN401
            plan = await s.made._read(*of)

            async def one() -> Any:  # noqa: ANN401
                async for row in plan.rows:
                    yield row
                    raise RuntimeError("the connection broke")

            return replace(plan, rows=one())

        with pytest.raises(RuntimeError, match="broke"):
            await prepare_next(s.grid.work, s.grid.acme, broken, actor=SYSTEM)
        assert (await s.copy(copy))["status"] == "preparing" and await s.shown(copy) == {}
        await give_up(s.grid.work, s.grid.acme, actor=SYSTEM)
        failed = await s.copy(copy)
        assert (failed["status"], failed["error_code"]) == ("failed", "preparation_failed")
        assert same_actions(await actions(s, copy), "requested", "failed")
        await s.sent(share)  # asked for again, it goes

    shop(scenario)


def test_giving_up_fails_the_copy_that_was_tried_and_no_other(shop: Run) -> None:
    async def scenario(s: Shop) -> None:
        supplier, _ = await s.reader()
        shares = [await s.share(supplier, item) for item in ("I1", "I2")]
        asked = await s.ask("POST", "/supplier-copies", json={"share_ids": shares})
        first, second = (each["id"] for each in asked.json()["copies"])

        async def broken(*_: Any) -> Any:  # noqa: ANN401
            raise RuntimeError("the connection broke")

        with pytest.raises(RuntimeError, match="broke"):
            await prepare_next(s.grid.work, s.grid.acme, broken, actor=SYSTEM)
        tried = min(first, second)
        assert (await s.ask("POST", f"/supplier-copies/{tried}:withdraw")).status_code == 200
        await give_up(s.grid.work, s.grid.acme, actor=SYSTEM)
        assert (await s.copy(max(first, second)))["status"] == "preparing"
        assert await prepare_next(s.grid.work, s.grid.acme, s.made._read, actor=SYSTEM)

    shop(scenario)


def test_a_location_that_the_plan_does_not_have_is_named(shop: Run) -> None:
    async def scenario(s: Shop) -> None:
        supplier, _ = await s.reader()
        known = sorted(keys["location"] for keys in series() if keys["product"] == "I1")[0]
        for by_location in (False, True):
            share = await s.share(supplier, "I1", locations=[known, "L-NONE"], by_location=by_location)
            [copy] = await s.prepare(share)
            found = await s.copy(copy)
            assert (found["status"], found["missing"], found["missing_locations"]) == ("ready", [], ["L-NONE"])
        [copy] = await s.prepare(await s.share(supplier, "I1"))
        assert (await s.copy(copy))["missing_locations"] == []

    shop(scenario)


def test_the_numbers_of_an_old_copy_go_after_90_days(shop: Run) -> None:
    async def scenario(s: Shop) -> None:
        supplier, person = await s.reader()
        old, kept = await s.sent(await s.share(supplier, "I1")), await s.sent(await s.share(supplier, "I2"))
        for each in (old, kept):
            assert (await s.ask("POST", f"/supplier-copies/{each}:withdraw")).status_code == 200
        for each, days in ((old, 91), (kept, 89)):
            back = "UPDATE suppliers.copies SET closed_at = closed_at - $2::interval WHERE id = $1"
            await s.sql.admin(back, uuid.UUID(each), timedelta(days=days))
        assert await prepare_next(s.grid.work, s.grid.acme, s.made._read, actor=SYSTEM)
        assert not await prepare_next(s.grid.work, s.grid.acme, s.made._read, actor=SYSTEM)
        assert await s.shown(old) == {} and await s.shown(kept)
        found = await s.copy(old)
        assert found["lines_deleted_at"] and found["sent_by"] and found["lines"] == 1  # who sent what, and when, stays
        assert await s.read(person) == {}

    shop(scenario)


def test_the_workflow_writes_what_was_asked_for(shop: Run) -> None:
    async def scenario(s: Shop) -> None:
        g = s.grid
        supplier, _ = await s.reader()
        shares = [await s.share(supplier, item) for item in ("I1", "I2", "I3")]
        asked = await s.ask("POST", "/supplier-copies", json={"share_ids": shares})
        copies = [each["id"] for each in asked.json()["copies"]]
        worker = Worker(
            g.temporal,
            task_queue=PROJECTION_TASK_QUEUE,
            workflows=[suppliers.SupplierCopiesWorkflow],
            activities=[s.made.prepare, s.made.give_up],
            interceptors=[TenantGrantInterceptor(grants(), GrantRuns.in_postgres(g.work))],
        )
        async with work_as(API) as api, worker:
            start = (g.temporal, grants(), StartedRuns.in_postgres(api), api, g.acme, "all")
            assert await suppliers.start_due_copies(*start, datetime.now(UTC)) is not None
            handle = g.temporal.get_workflow_handle(workflow_id(str(g.acme.tenant_id), suppliers.COPIES_KIND, "all"))
            async with asyncio.timeout(60):
                await handle.result()
            later = await suppliers.start_due_copies(*start, datetime.now(UTC))
        assert [(await s.copy(each))["status"] for each in copies] == ["ready"] * 3
        assert later is None or later > datetime.now(UTC)  # when the next old numbers go

    shop(scenario)


def test_a_plan_that_is_not_all_there_makes_no_copy(shop: Run) -> None:
    async def scenario(s: Shop) -> None:
        supplier, _ = await s.reader()
        asked = await s.ask("POST", "/supplier-copies", json={"share_ids": [await s.share(supplier, "I1")]})
        count = "UPDATE planning.grid_loads SET rows = rows + $1 WHERE kind = 'run'"
        await s.sql.admin(count, 1)
        try:
            with pytest.raises(ProjectionMismatch, match="ClickHouse holds"):
                await prepare_next(s.grid.work, s.grid.acme, s.made._read, actor=SYSTEM)
        finally:
            await s.sql.admin(count, -1)
        assert await s.shown(asked.json()["copies"][0]["id"]) == {}
        assert await prepare_next(s.grid.work, s.grid.acme, s.made._read, actor=SYSTEM)

    shop(scenario)


def test_another_plan_does_not_change_what_was_sent(shop: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    """The last test: it publishes the plan that the others would find. That one has a fold of its first edits, one
    that failed, and one after the fold."""

    async def scenario(s: Shop) -> None:
        supplier, person = await s.reader()
        share = await s.share(supplier, "I1", "I2", "I3")
        first = await s.sent(share)
        [waiting] = await s.prepare(share)
        before = await s.read(person)
        same(before[first], s.expected({"I1", "I2", "I3"}, None, 4, by_location=False))

        published = replace(s.plan)
        draft = await Plan.new(s.grid)
        with monkeypatch.context() as patched:
            patched.setattr(edits, "FOLD_ROWS", 0)
            await draft.edit("scale", 3)
            nothing = ("product", 1, ["I3"])
            for operation, value in (("set_total", 0), ("scale", 2)):
                assert (await draft.post(operation, value, nothing)).status_code == 202
            await draft.apply()
            draft.expect("set_total", 0, nothing)
            assert (await draft.ask("GET", "/adjustments")).json()["items"][0]["status"] == "failed"
        folds = "SELECT seq FROM planning.adjustment_folds WHERE plan_version_id = $1"
        assert await s.sql.admin(folds, uuid.UUID(draft.id)) != "SELECT 0"
        await draft.edit("scale", 5, ("product", 1, ["I1"]))
        again = await s.prepare(share)  # a draft is nothing to a supplier
        same(await s.shown(again[0]), before[first])
        await s.publish(draft)
        assert draft.id != published.id
        assert await s.read(person) == before
        refused(await s.send(waiting), 409, "supplier_copy_wrong_state")  # the later one took its place
        refused(await s.send(again[0]), 409, "supplier_copy_outdated")
        await s.sent(share)
        [now] = (await s.read(person)).values()
        same(now, s.expected({"I1", "I2", "I3"}, None, 4, by_location=False))
        assert now != before[first]

    shop(scenario)
