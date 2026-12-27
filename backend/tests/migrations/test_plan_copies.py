"""A plan version made from an earlier one, with its edits (issue #433, 05-planning-engine §5.4), through the API, in
PostgreSQL and in ClickHouse, on the plans of `test_plan_adjustments.py`. Run `make up` first, then
`pytest -m integration`."""

from __future__ import annotations

import asyncio
import random
import uuid
from collections.abc import Sequence
from datetime import timedelta
from typing import Any

import asyncpg
import httpx
import pytest
import test_plan_grid
from local_database import connect_as
from test_forecast_runs import ACTOR, AS_OF, HORIZON, manifest
from test_plan_adjustments import APPROVER, PLANNER, Numbers, Plan, Run, grid, refused, same
from test_plan_grid import PLANNING_ADMIN, WEEKS, Grid, series, tree

from horizon.core.clickhouse import ClickHouse, ClickHouseError
from horizon.core.clickhouse_loads import ProjectionMismatch
from horizon.core.db_roles import API
from horizon.core.http.errors import WorkflowsUnavailable
from horizon.modules.forecasting.application import runs
from horizon.modules.planning.application import grid as grid_rules
from horizon.modules.planning.domain import edits as rules
from horizon.modules.planning.http import grid as grid_routes
from horizon.modules.planning.infrastructure import adjustments_table
from horizon.modules.planning.workflows import grid_load_starter

__all__ = ["grid"]  # the fixture: a stack of this file's own
pytestmark = [pytest.mark.integration, pytest.mark.slow]

I0, I1, PLACE = ("product", 1, ["I0"]), ("product", 1, ["I1"]), ("location", 1, ["L1"])
BRAND = ("product", 2, ["PR2-1"])  # of the items I2 and I3
Rows = list[dict[str, Any]]


def rows(factor: float = 1.0, *, later: int = 0, demand_types: Sequence[str | None] = (None,)) -> Rows:
    """The grid's forecast multiplied by a factor, from some weeks later."""
    found = test_plan_grid.forecast_rows(demand_types)
    for row in found:
        row["period_start"] += timedelta(weeks=later)
        for name in ("forecast", "p10", "p50", "p90"):
            row[name] *= factor
    return found


async def publish(g: Grid, found: Rows) -> uuid.UUID:
    """A run with this forecast, which becomes the published one."""
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(test_plan_grid, "forecast_rows", lambda _: found)
        return await g.run()


def numbers(factor: float = 1.0) -> Numbers:
    return [[factor * (place * 10 + lag) for lag in range(1, HORIZON + 1)] for place in range(len(series()))]


async def planned(g: Grid) -> Plan:
    """A draft on a published run with the grid's own forecast."""
    plan = Plan(g, await g.plan(await publish(g, rows())), numbers())
    await g.load(plan.id)
    return plan


async def ask_copy(plan: Plan, run_id: uuid.UUID | None = None, role: str = PLANNER, key: str = "") -> httpx.Response:
    g, body = plan.grid, {"name": "February"} | ({} if run_id is None else {"run_id": str(run_id)})
    headers = g.api.caller(g.acme, (role,)) | ({"Idempotency-Key": key} if key else {})
    return await g.api.http.post(f"/v1/plan-versions/{plan.id}:copy", headers=headers, json=body)


async def copied(plan: Plan, run_id: uuid.UUID | None = None, base: Numbers | None = None) -> Plan:
    """A copy, loaded, with its edits applied."""
    made = await ask_copy(plan, run_id)
    assert made.status_code == 201, made.text
    assert made.json()["based_on"] == plan.id and made.json()["status"] == "draft"
    copy = Plan(plan.grid, made.json()["id"], base or [list(row) for row in plan.numbers])
    await plan.grid.load(copy.id)
    await copy.apply()
    return copy


async def log(plan: Plan) -> list[dict[str, Any]]:
    """In order."""
    found: list[dict[str, Any]] = (await plan.ask("GET", "/adjustments", params={"limit": 200})).json()["items"]
    return found[::-1]


async def report(plan: Plan, **params: Any) -> list[dict[str, Any]]:  # noqa: ANN401
    answer = await plan.ask("GET", "/carried-adjustments", "viewer", params=params)
    assert answer.status_code == 200, answer.text
    return answer.json()["items"]  # type: ignore[no-any-return]


async def kept(plan: Plan) -> list[Any]:
    """All that a version is, in PostgreSQL and in ClickHouse."""
    g, id_ = plan.grid, uuid.UUID(plan.id)
    tables = {"plan_versions": "id", "plan_version_hierarchies": "plan_version_id", "adjustments": "plan_version_id"}
    found: list[Any] = [
        sorted(map(str, await g.admin.fetch(f"SELECT * FROM planning.{table} WHERE {name} = $1", id_)))  # noqa: S608
        for table, name in tables.items()
    ]
    query = "SELECT count() AS n, sum(cityHash64(*)) AS h FROM {} WHERE plan_version_id = {{version:UUID}}"
    reader = await g.serving.identities.reader(g.acme.tenant_id)
    for table in ("plan_edits_all", "plan_folds_all"):
        found.append(await g.serving.clickhouse.query(reader, query.format(table), {"version": id_}))
    return found


def test_a_copy_has_the_same_numbers_at_every_level(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan, chance = await planned(g), random.Random(433)  # noqa: S311 - a repeatable test
        made: list[dict[str, Any]] = []
        undone = 0
        for _ in range(20):
            if made and chance.random() < 0.35:
                edit = chance.choice(made[-3:])
                undo = (await plan.ask_undo(edit)).json()
                if undo.get("code") != "adjustment_built_on":
                    made.append(await plan.undone(edit, undo))
                    undone += 1
                continue
            hierarchy, level = chance.choice(["product", "location", "customer"]), chance.choice([1, 2, 5])
            code = chance.choice(sorted(code for code in plan.sums(hierarchy, level) if code is not None))
            operation = chance.choice(["set_total", "delta", "scale"])
            value = {"set_total": 4000.0, "delta": 250.5, "scale": 0.6}[operation]
            first = WEEKS[chance.randrange(HORIZON)].isoformat()
            made.append(await plan.edit(operation, value, (hierarchy, level, [code]), first=first))
        assert undone >= 3

        await publish(g, rows(2))  # a newer run changes no copy that stays on its own
        copy = await copied(plan)
        assert same(await copy.everything(), await plan.everything())
        await copy.check()
        for one in ("run_id", "hierarchies"):
            assert (await copy.ask("GET", "")).json()[one] == (await plan.ask("GET", "")).json()[one]
        # Every edit that counts is there once, in order, as it was made; an undone one is not, nor its undo.
        found, earlier = await log(copy), {edit["seq"]: edit for edit in await log(plan)}
        gone: set[int] = set()
        for edit in reversed(earlier.values()):
            if edit["undoes"] is not None and edit["seq"] not in gone:
                gone |= {edit["seq"], edit["undoes"]}
        assert [edit["carried_from"] for edit in found] == [seq for seq in earlier if seq not in gone]
        assert [edit["seq"] for edit in found] == list(range(1, len(found) + 1))
        assert {edit["status"] for edit in found} == {"applied"}
        for edit in found:
            for name in ("operation", "value", "scope", "first", "last", "reason", "created_by"):
                assert edit[name] == earlier[edit["carried_from"]][name]
        assert await report(copy) == []
        assert await report(copy, threshold=0) == []
        # A copy of the copy is the same plan again.
        assert same(await (await copied(copy)).everything(), await plan.everything())

    grid(scenario)


def test_a_copy_has_edits_of_its_own(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        await plan.edit("set_total", 3000, I0)
        await plan.edit("scale", 1.5, PLACE)
        copy = await copied(plan)
        before = await plan.everything()
        first, second = await log(copy)
        refused(await copy.ask_undo(first), 409, "adjustment_built_on")
        copy.added = {1: plan.added[1], 2: plan.added[2]}
        await copy.undo(second)
        await copy.undo(first)
        own = await copy.edit("delta", 40, I1)
        assert own["carried_from"] is None
        await copy.check()
        assert same(await plan.everything(), before)
        await plan.edit("scale", 3, BRAND)
        await copy.check()
        await plan.check()

    grid(scenario)


def test_the_earlier_version_does_not_change(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        await plan.edit("scale", 2, I0)
        await plan.undo(await plan.edit("delta", 100, I1))

        async def move(to: str, role: str) -> None:
            headers = g.api.caller(g.acme, (role,)) | {"If-Match": "*"}
            assert (await g.api.http.post(f"/v1/plan-versions/{plan.id}:{to}", headers=headers)).status_code == 200

        # In every state, and on another run too.
        for step in (None, ("submit", PLANNER), ("publish", APPROVER), ("freeze", APPROVER)):
            if step is not None:
                await move(*step)
            before = await kept(plan)
            await (await copied(plan)).edit("scale", 5)
            assert await kept(plan) == before
        await copied(plan, await publish(g, rows(3)))
        assert await kept(plan) == before
        for role in ("viewer", APPROVER, "contributor"):
            assert (await ask_copy(plan, role=role)).status_code == 403

    grid(scenario)


def test_a_total_keeps_its_target_on_a_newer_run(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        weeks = {"first": WEEKS[2].isoformat(), "last": WEEKS[4].isoformat()}
        await plan.edit("set_total", 3000, I0, **weeks)
        await plan.edit("set_total", 9000, BRAND, PLACE)
        copy = await copied(plan, await publish(g, rows(1.5, later=1)), numbers(1.5))
        # The same weeks are one place earlier in a run that starts a week later.
        cells = [(row, week - 1) for row, week in copy.cells(I0, **weeks)]
        total = sum(copy.numbers[row][week] for row, week in cells)
        for row, week in cells:
            copy.numbers[row][week] *= 3000 / total
        first, second = await log(copy)
        assert (first["status"], first["first"], first["last"]) == ("applied", weeks["first"], weeks["last"])
        assert sum(copy.numbers[row][week] for row, week in cells) == pytest.approx(3000)
        await copy.check()
        # The second was of all the weeks, and the first of them is over.
        assert (second["status"], second["error_code"]) == ("failed", "periods_gone")

        whole = await copied(plan, await publish(g, rows(0.5)), numbers(0.5))
        whole.expect("set_total", 3000, I0, **weeks)
        whole.expect("set_total", 9000, BRAND, PLACE)
        await whole.check()

    grid(scenario)


def test_relative_edits_apply_to_the_new_forecast(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        await plan.edit("scale", 1.2, BRAND)
        await plan.edit("delta", 500, PLACE)
        await plan.edit("set_total", 2000, I0)
        await plan.edit("scale", 0.5, I0, first=WEEKS[3].isoformat())
        copy = await copied(plan, await publish(g, rows(2)), numbers(2))
        copy.expect("scale", 1.2, BRAND)
        copy.expect("delta", 500, PLACE)
        copy.expect("set_total", 2000, I0)
        copy.expect("scale", 0.5, I0, first=WEEKS[3].isoformat())
        await copy.check()

    grid(scenario)


def test_an_edit_whose_periods_are_partly_gone(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        over = {"first": WEEKS[0].isoformat(), "last": WEEKS[1].isoformat()}  # both weeks will be over
        partly = {"first": WEEKS[0].isoformat(), "last": WEEKS[3].isoformat()}
        await plan.edit("scale", 2, I0, **over)
        for operation, value in (("set_total", 900), ("delta", 90), ("scale", 3)):
            await plan.edit(operation, value, I1, **partly)
        copy = await copied(plan, await publish(g, rows(later=2)), numbers())
        for row, week in copy.cells(I1):
            copy.numbers[row][week] *= 3 if week < 2 else 1
        await copy.check()
        found = [(edit["status"], edit["error_code"]) for edit in await log(copy)]
        assert found == [("failed", "periods_gone")] * 3 + [("applied", None)]

    grid(scenario)


def test_the_report_lists_what_changed_and_what_was_not_applied(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        doubled = await plan.edit("scale", 2, I0)
        raised = await plan.edit("delta", 100, I1)
        total = await plan.edit("set_total", 9000, BRAND)
        gone = await plan.edit("scale", 2, ("product", 1, ["I7"]))
        found = [row for row in rows(1.08) if row["item_code"] != "I7"]
        refused(await ask_copy(plan, uuid.uuid4()), 404, "run_not_found")
        copy_id = (await ask_copy(plan, await publish(g, found))).json()["id"]
        copy = Plan(g, copy_id)
        refused(await copy.ask("GET", "/carried-adjustments"), 409, "adjustments_pending")
        await g.load(copy.id)
        await copy.apply()

        listed = await report(copy)
        assert [edit["carried_from"] for edit in listed] == [total["seq"], gone["seq"]]
        assert listed[0]["delta_before"] == pytest.approx(total["delta"])
        now = 9000 - 1.08 * (9000 - total["delta"])
        assert listed[0]["delta"] == pytest.approx(now) and abs(now - total["delta"]) > 0.1 * abs(total["delta"])
        assert (listed[1]["status"], listed[1]["error_code"]) == ("failed", "nothing_to_spread")
        assert (listed[1]["delta"], listed[1]["delta_before"]) == (None, pytest.approx(gone["delta"]))

        closer = await report(copy, threshold=0.05)
        assert [edit["carried_from"] for edit in closer] == [doubled["seq"], total["seq"], gone["seq"]]
        assert closer[0]["delta"] == pytest.approx(1.08 * doubled["delta"])
        assert raised["seq"] not in {edit["carried_from"] for edit in await report(copy, threshold=0)}
        page = (await copy.ask("GET", "/carried-adjustments", params={"limit": 1})).json()
        rest = await report(copy, limit=1, cursor=page["next_cursor"])
        assert [*page["items"], *rest] == listed
        # An edit made in the copy is not in it, and a version made from none has an empty one.
        assert (await copy.post("scale", 9)).status_code == 202
        assert await report(copy) == listed
        assert await report(plan) == []
        assert (await copy.ask("GET", "/carried-adjustments", params={"threshold": -1})).status_code == 422
        other = await g.ask("GET", f"/plan-versions/{copy.id}/carried-adjustments", PLANNER, tenant=g.other)
        refused(other, 404, "plan_version_not_found")

    grid(scenario)


def test_a_repeated_copy_is_one_copy(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        await plan.edit("scale", 2, I0)
        key = str(uuid.uuid4())
        first = await ask_copy(plan, key=key)
        again = await ask_copy(plan, key=key)
        assert first.status_code == 201 and again.json()["id"] == first.json()["id"], again.text
        copy = Plan(g, first.json()["id"], [list(row) for row in plan.numbers])
        await g.load(copy.id)
        await asyncio.gather(copy.apply(), copy.apply(), return_exceptions=True)
        await copy.apply()
        assert len(await log(copy)) == 1
        await copy.check(("product", 1))
        audited = "SELECT details FROM audit.events WHERE action = 'plan_version.created' AND target_id = $1"
        (event,) = await g.admin.fetch(audited, copy.id)
        assert plan.id in str(event["details"])

    grid(scenario)


def test_a_copy_waits_for_the_edits_of_the_earlier_version(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        assert (await plan.post("scale", 2, I0)).status_code == 202
        waiting = await ask_copy(plan)
        refused(waiting, 409, "adjustments_pending")
        assert waiting.headers["retry-after"] == "3"
        await plan.apply()
        plan.expect("scale", 2, I0)
        await (await copied(plan)).check(("product", 1))

    grid(scenario)


def test_edits_wait_for_the_load_of_their_run(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        await plan.edit("scale", 2, BRAND)
        made = await ask_copy(plan, await publish(g, rows(2)))
        copy = Plan(g, made.json()["id"], numbers(2))
        copy.expect("scale", 2, BRAND)
        async with g.worker(), asyncio.timeout(90):  # nothing asked for the load but the copy
            while (await log(copy))[0]["status"] == "pending":
                await asyncio.sleep(0.2)
        await copy.check()

    grid(scenario)


def test_a_copy_is_made_when_its_edits_cannot_be_started(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        await plan.edit("scale", 2, BRAND)
        run_id = await publish(g, rows(2))

        async def unavailable(*_: object) -> None:
            raise WorkflowsUnavailable("a test")

        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(grid_load_starter, "start_edits", unavailable)
            made = await ask_copy(plan, run_id)
        assert made.status_code == 201, made.text
        copy = Plan(g, made.json()["id"], numbers(2))
        copy.expect("scale", 2, BRAND)
        async with g.worker(), asyncio.timeout(90):
            # The report starts them again.
            while (await copy.ask("GET", "/carried-adjustments")).status_code != 200:
                await asyncio.sleep(0.5)
        await copy.check(("product", 1))

    grid(scenario)


async def seen_applied(copy: Plan) -> None:
    """Somebody who only looks at the grid sees the edits in the end."""
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(grid_routes, "LOST_AFTER", timedelta())
        async with copy.grid.worker(), asyncio.timeout(90):
            while (await copy.grid.query([("product", 8)], copy.id)).json().get("pending") is not False:
                await asyncio.sleep(0.5)
    await copy.check(("product", 1))


def test_the_grid_asks_again_for_edits_that_were_lost(grid: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        await plan.edit("scale", 2, BRAND)

        async def unavailable(*_: object) -> None:
            raise WorkflowsUnavailable("a test")

        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(grid_load_starter, "start_edits", unavailable)
            made = await ask_copy(plan)
        copy = Plan(g, made.json()["id"], [list(row) for row in plan.numbers])
        await seen_applied(copy)

        # The load of a copy on a newer run that failed for good, and is tried again later.
        async def broken(*_: object) -> None:
            raise ProjectionMismatch("a test")

        failed = "SELECT count(*) FROM planning.grid_load_failures WHERE plan_version_id = $1"
        async with g.worker(broken), asyncio.timeout(60):
            made = await ask_copy(plan, await publish(g, rows(2)))
            copy = Plan(g, made.json()["id"], numbers(2))
            while not await g.admin.fetchval(failed, uuid.UUID(copy.id)):
                await asyncio.sleep(0.2)
        refused(await copy.ask("GET", "/carried-adjustments"), 409, "adjustments_pending")
        assert (await log(copy))[0]["status"] == "pending"
        monkeypatch.setattr(grid_rules, "FAILED_FOR", timedelta())
        copy.expect("scale", 2, BRAND)
        await seen_applied(copy)

    grid(scenario)


def test_many_edits_are_folded_while_they_are_applied(grid: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rules, "FOLD_ROWS", len(series()))

    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        for turn in range(7):
            await plan.edit(*(("scale", 1.1) if turn % 2 else ("delta", 50.0)))
        await plan.edit("scale", 2, I0)

        # Every fold is of edits that have ended, while the others still wait.
        waiting: list[int] = []
        record = adjustments_table.record_fold

        async def watched(connection: Any, tenant_id: uuid.UUID, id_: uuid.UUID, seq: int, count: int) -> None:  # noqa: ANN401
            rows = await g.admin.fetch(
                "SELECT seq FROM planning.adjustments WHERE plan_version_id = $1 AND status = 'pending'", id_
            )
            assert all(row["seq"] > seq for row in rows)
            waiting.append(len(rows))
            await record(connection, tenant_id, id_, seq, count)

        monkeypatch.setattr(adjustments_table, "record_fold", watched)
        copy = await copied(plan)
        assert (await copy.folds(), waiting) == ([2, 4, 6, 8], [6, 4, 2, 0])
        assert same(await copy.everything(), await plan.everything())
        await copy.check()
        # An undo takes back what its edit added, which a fold also has.
        copy.added = dict(plan.added)
        found = await log(copy)
        for edit in found[:-3:-1]:
            await copy.undo(edit)
        await copy.check()

        # A fold that is refused for now holds no edit back, and is asked for again in the end.
        real = ClickHouse.insert

        async def busy(self: ClickHouse, who: Any, sql: str, *args: Any, **options: Any) -> None:  # noqa: ANN401
            if "plan_folds" in sql:
                raise ClickHouseError(202, "TEST")
            await real(self, who, sql, *args, **options)

        made = Plan(g, (await ask_copy(plan)).json()["id"], [list(row) for row in plan.numbers])
        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(ClickHouse, "insert", busy)
            with pytest.raises(ClickHouseError):
                await made.apply()
        assert {edit["status"] for edit in await log(made)} == {"applied"} and await made.folds() == []
        await made.check()
        await made.apply()
        assert await made.folds() == [8]
        await made.check()

    grid(scenario)


def test_a_carried_edit_keeps_its_demand_type(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = Plan(g, await g.plan(await publish(g, rows(demand_types=("order",)))), numbers())
        await g.load(plan.id)
        await plan.edit("scale", 2)
        run_id = await publish(g, rows(demand_types=("order", "shipment")))
        copy = await copied(plan, run_id)
        (edit,) = await log(copy)
        assert (edit["demand_type"], edit["delta"]) == ("order", pytest.approx(sum(map(sum, numbers()))))

        async def total(kind: str) -> dict[str, float]:
            (row, *others) = (await g.query([("product", 8)], copy.id, demand_type=kind)).json()["rows"]
            return {name: sum(row[name]) + sum(sum(one[name]) for one in others) for name in ("values", "consensus")}

        ordered, shipped = await total("order"), await total("shipment")
        assert ordered["consensus"] == pytest.approx(2 * ordered["values"])
        assert shipped["consensus"] == shipped["values"]

        # One that has no type to name is not spread over several.
        untyped = await planned(g)
        await untyped.edit("scale", 2)
        copy = await copied(untyped, await publish(g, rows(demand_types=("order", "shipment"))))
        (edit,) = await report(copy)
        assert (edit["status"], edit["error_code"]) == ("failed", "demand_type_required")

    grid(scenario)


def test_a_run_of_another_scope_is_refused(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan, run_id = await planned(g), uuid.uuid4()
        other = manifest(g.snapshot_id, as_of=AS_OF, scope="other")
        await runs.register_run(g.work, g.acme, run_id, other, code_version="test", actor=ACTOR)
        await runs.complete_run(g.work, g.acme, run_id, "0" * 64, actor=ACTOR)
        assert await runs.publish_run(g.work, g.acme, run_id, actor=ACTOR)
        refused(await ask_copy(plan, run_id), 422, "run_of_another_scope")
        assert await g.admin.fetchval("SELECT count(*) FROM forecasting.run_pins WHERE run_id = $1", run_id) == 0

    grid(scenario)


def test_the_database_keeps_where_edits_came_from(grid: Run, file_stack: Any) -> None:  # noqa: ANN401
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        await plan.edit("scale", 2, I0)
        copy = Plan(g, (await ask_copy(plan)).json()["id"])
        columns = "tenant_id, plan_version_id, operation, value, scope, first_period, last_period, reason, created_by"
        again = (
            f"INSERT INTO planning.adjustments (id, seq, base_seq, carried_from, {columns}) "  # noqa: S608
            f"SELECT gen_random_uuid(), 2, 1, carried_from, {columns} FROM planning.adjustments "
            f"WHERE plan_version_id = '{copy.id}'"
        )
        connection = await connect_as(API, file_stack.database)
        try:
            async with connection.transaction():
                await connection.execute("SELECT set_config('app.tenant_id', $1, true)", str(g.acme.tenant_id))
                with pytest.raises(asyncpg.UniqueViolationError):
                    async with connection.transaction():
                        await connection.execute(again)
        finally:
            await connection.close()
        broken = asyncpg.CheckViolationError
        with pytest.raises(broken):
            await g.admin.execute(
                "UPDATE planning.adjustments SET carried_from = 9 WHERE plan_version_id = $1", uuid.UUID(copy.id)
            )
        with pytest.raises(broken):
            await g.admin.execute(
                "UPDATE planning.plan_versions SET based_on = NULL, revision = 2, status = 'in_review', "
                "submitted_at = now(), submitted_by = 'x' WHERE id = $1",
                uuid.UUID(copy.id),
            )

    grid(scenario)


def test_a_copy_keeps_its_hierarchies_on_the_same_run_only(grid: Run) -> None:
    """The last test: it moves the item I0 to the brand of I2 and I3 for good."""

    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        await plan.edit("scale", 2, BRAND)
        moved = tree("product") | {"base_version": 1}
        for leaf in moved["leaves"]:
            leaf["node_code"] = "PR2-1" if leaf["member_code"] == "I0" else leaf["node_code"]
        made = await g.ask("POST", "/hierarchies/product/versions", PLANNING_ADMIN, json=moved)
        assert made.status_code == 201, made.text

        before = (await plan.ask("GET", "")).json()["hierarchies"]
        copy = await copied(plan)
        assert (await copy.ask("GET", "")).json()["hierarchies"] == before
        assert same(await copy.everything(), await plan.everything())
        await copy.check()

        newer = await copied(plan, await publish(g, rows()), numbers())
        assert (await newer.ask("GET", "")).json()["hierarchies"] == before | {"product": 2}
        newer.expect("scale", 2, BRAND)
        newer.expect("scale", 2, I0)
        await newer.check(("product", 1), ("location", 1))

    grid(scenario)
