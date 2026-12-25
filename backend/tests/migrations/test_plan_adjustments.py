"""The edits of a plan version (issue #431, ADR-0025), through the API, in PostgreSQL and in ClickHouse: the plan of
`test_plan_grid.py`, whose every number is known, edited here and in Python side by side. Run `make up` first, then
`pytest -m integration`."""

from __future__ import annotations

import asyncio
import random
import uuid
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterator
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import date
from itertools import product as every
from typing import Any

import asyncpg
import httpx
import pytest
from conftest import connect_as
from test_forecast_runs import HORIZON
from test_plan_grid import KEYS, LEVELS, UNPLACED, WEEKS, Grid, build, node, series

from horizon.core.clickhouse import ClickHouse, ClickHouseError
from horizon.core.db_roles import API, WORKER
from horizon.modules.planning.application.apply_edits import apply_edits

pytestmark = [pytest.mark.integration, pytest.mark.slow]

PLANNER, APPROVER = "demand-planner", "approver"
Numbers = list[list[float]]  # by series, by week


@dataclass
class Plan:
    """A draft of the grid's run, and what its numbers have to be."""

    grid: Grid
    id: str
    numbers: Numbers = field(default_factory=list)

    @classmethod
    async def new(cls, grid: Grid) -> Plan:
        found = await grid.ask("GET", f"/plan-versions/{grid.version}")
        numbers = [[float(place * 10 + lag) for lag in range(1, HORIZON + 1)] for place in range(len(series()))]
        return cls(grid, await grid.plan(found.json()["run_id"]), numbers)

    async def ask(self, method: str, path: str, *roles: str, **options: Any) -> httpx.Response:  # noqa: ANN401
        return await self.grid.ask(method, f"/plan-versions/{self.id}{path}", *(roles or (PLANNER,)), **options)

    async def seq(self) -> int:
        found: int = (await self.grid.query([("product", 8)], self.id)).json()["seq"]
        return found

    async def post(self, operation: str, value: float, *scope: Any, **body: Any) -> httpx.Response:  # noqa: ANN401
        """Without `base_seq`, the author has seen everything."""
        if "base_seq" not in body:
            newest = (await self.ask("GET", "/adjustments", params={"limit": 1})).json()["items"]
            body["base_seq"] = newest[0]["seq"] if newest else 0
        headers = {"Idempotency-Key": body.pop("key")} if "key" in body else {}
        sent = {"operation": operation, "value": value, "scope": levels(*scope), "reason": "A test", **body}
        method, path = "POST", f"/plan-versions/{self.id}/adjustments"
        caller = self.grid.api.caller(self.grid.acme, (PLANNER,)) | headers
        return await self.grid.api.http.request(method, f"/v1{path}", headers=caller, json=sent)

    async def preview(self, operation: str, value: float, *scope: Any, **body: Any) -> httpx.Response:  # noqa: ANN401
        sent = {"operation": operation, "value": value, "scope": levels(*scope), **body}
        return await self.ask("POST", "/adjustments:preview", json=sent)

    async def apply(self, up_to: int = 1000) -> None:
        g = self.grid
        s = g.serving
        await apply_edits(g.work, s.clickhouse, s.identities, g.acme, uuid.UUID(self.id), up_to)

    async def edit(self, operation: str, value: float, *scope: Any, **body: Any) -> dict[str, Any]:  # noqa: ANN401
        """Make an edit, apply it, and do the same to `numbers`."""
        made = await self.post(operation, value, *scope, **body)
        assert made.status_code == 202, made.text
        await self.apply()
        self.expect(operation, value, *scope, first=body.get("first"), last=body.get("last"))
        (edit,) = (await self.ask("GET", "/adjustments", params={"limit": 1})).json()["items"]
        assert edit["status"] == "applied", edit
        return edit  # type: ignore[no-any-return]

    def cells(self, *scope: Any, first: str | None = None, last: str | None = None) -> list[tuple[int, int]]:  # noqa: ANN401
        weeks = [
            place
            for place, week in enumerate(WEEKS)
            if (first is None or week >= date.fromisoformat(first))
            and (last is None or week <= date.fromisoformat(last))
        ]
        rows = [
            place
            for place, keys in enumerate(series())
            if all(node(name, keys[name], level) in codes for name, level, codes in scope)
        ]
        return [(row, week) for row in rows for week in weeks]

    def expect(self, operation: str, value: float, *scope: Any, **periods: str | None) -> None:  # noqa: ANN401
        cells = self.cells(*scope, **periods)
        total = sum(self.numbers[row][week] for row, week in cells)
        after = {"set_total": value, "delta": total + value, "scale": total * value}[operation]
        for row, week in cells:
            self.numbers[row][week] *= after / total

    def sums(self, hierarchy: str, level: int) -> dict[str | None, list[float]]:
        found: dict[str | None, list[float]] = defaultdict(lambda: [0.0] * HORIZON)
        for keys, values in zip(series(), self.numbers, strict=True):
            row = found[node(hierarchy, keys[hierarchy], level)]
            for week, value in enumerate(values):
                row[week] += value
        return dict(found)

    async def consensus(self, hierarchy: str, level: int) -> dict[str | None, list[float]]:
        answer = await self.grid.query([(hierarchy, level)], self.id)
        assert answer.status_code == 200, answer.text
        return {row["code"]: row["consensus"] for row in answer.json()["rows"]}

    async def check(self, *levels_: tuple[str, int]) -> None:
        for hierarchy, level in levels_ or tuple((name, level) for name in KEYS for level in (1, 3, 8)):
            found, expected = await self.consensus(hierarchy, level), self.sums(hierarchy, level)
            assert set(found) == set(expected)
            for code, values in found.items():
                assert values == pytest.approx(expected[code], rel=1e-9, abs=1e-5), (hierarchy, level, code)
                assert min(values) >= 0


def levels(*scope: tuple[str, int, list[str | None]]) -> list[dict[str, Any]]:
    return [{"hierarchy": name, "level": level, "codes": codes} for name, level, codes in scope]


def refused(answer: httpx.Response, status: int, code: str) -> dict[str, Any]:
    assert (answer.status_code, answer.json()["code"]) == (status, code), answer.text
    return answer.json()  # type: ignore[no-any-return]


@pytest.fixture(scope="module")
def grid(file_stack: Any) -> Iterator[Callable[[Callable[[Grid], Awaitable[None]]], None]]:  # noqa: ANN401
    with asyncio.Runner() as runner:
        opened = AsyncExitStack[Any]()
        try:
            made = runner.run(build(file_stack, opened))
            made.api.app.state.rate_limiter = None  # one caller makes every request of this file
            yield lambda scenario: runner.run(scenario(made))  # type: ignore[arg-type]
        finally:
            runner.run(opened.aclose())


Run = Callable[[Callable[[Grid], Awaitable[None]]], None]


def test_an_edit_at_any_level_adds_up_at_every_other(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan, chance = await Plan.new(g), random.Random(431)  # noqa: S311 - a repeatable test
        for hierarchy, level in every(KEYS, (1, 2, 5, 8)):
            codes = [code for code in plan.sums(hierarchy, level) if code is not None]
            where = (hierarchy, level, [chance.choice(sorted(codes))])
            operation = chance.choice(["set_total", "delta", "scale"])
            value = {"set_total": 5000.0, "delta": 321.5, "scale": 0.7}[operation]
            first = chance.randrange(HORIZON)
            last = chance.randrange(first, HORIZON)
            await plan.edit(operation, value, where, first=WEEKS[first].isoformat(), last=WEEKS[last].isoformat())
        await plan.check(*every(KEYS, range(1, LEVELS + 1)))
        assert await plan.seq() == 16

    grid(scenario)


def test_the_grid_answers_both_measures(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await Plan.new(g)
        before = (await g.query([("product", 8)], plan.id)).json()
        assert all(row["consensus"] == row["values"] for row in before["rows"])
        assert (before["seq"], before["pending"]) == (0, False)
        await plan.edit("scale", 2, ("location", 1, ["L1"]))
        after = (await g.query([("product", 8)], plan.id, bucket="quarter")).json()
        weeks = (await g.query([("product", 8)], plan.id)).json()
        assert [row["values"] for row in weeks["rows"]] == [row["values"] for row in before["rows"]]
        assert [row["series"] for row in weeks["rows"]] == [row["series"] for row in before["rows"]]
        assert (weeks["seq"], weeks["pending"], weeks["measure"]) == (1, False, "statistical")
        for by_quarter, by_week in zip(after["rows"], weeks["rows"], strict=True):
            assert sum(by_quarter["consensus"]) == pytest.approx(sum(by_week["consensus"]))
        # Another plan on the same run has numbers of its own.
        other = (await g.query([("product", 8)], g.version)).json()
        assert [row["consensus"] for row in other["rows"]] == [row["values"] for row in before["rows"]]

    grid(scenario)


def test_a_filtered_edit_changes_only_what_passes(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await Plan.new(g)
        await plan.edit("set_total", 777, ("product", 3, ["PR3-0"]), ("channel", 1, ["H1"]), ("customer", 2, ["CU2-0"]))
        await plan.edit("scale", 3, ("product", 2, [None]))
        await plan.check()
        answer = await g.query([("product", 1)], plan.id, parents=[], filters=levels(("product", 1, [UNPLACED])))
        (row,) = answer.json()["rows"]
        assert row["consensus"] == pytest.approx([3 * value for value in row["values"]])

    grid(scenario)


def test_a_total_is_hit_and_nothing_is_negative(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan, where = await Plan.new(g), ("product", 1, ["I3"])
        edit = await plan.edit("set_total", 1234.5, where)
        total = sum((await plan.consensus("product", 1))["I3"])
        assert total == pytest.approx(1234.5, rel=1e-6) and edit["series"] == len(plan.cells(where)) // HORIZON
        refused(await plan.post("set_total", -1, where), 422, "invalid_adjustment")
        refused(await plan.post("delta", -1234.6, where), 422, "invalid_adjustment")
        await plan.edit("delta", -1234.5, where)
        assert (await plan.consensus("product", 1))["I3"] == pytest.approx([0] * HORIZON, abs=1e-6)
        # A total of zero starts again from the forecast's proportions.
        assert (await plan.preview("set_total", 100, where)).json()["basis"] == "statistical"
        made = await plan.post("set_total", 100, where)
        assert made.status_code == 202, made.text
        await plan.apply()
        row = next(row for row in (await g.query([("product", 1)], plan.id)).json()["rows"] if row["code"] == "I3")
        share = 100 / sum(row["values"])
        assert row["consensus"] == pytest.approx([share * value for value in row["values"]], rel=1e-5)

    grid(scenario)


def test_a_cell_with_nothing_to_spread_is_refused(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await Plan.new(g)
        refused(await plan.post("set_total", 5, ("product", 1, ["NO"])), 422, "nothing_to_spread")
        refused(await plan.preview("set_total", 5, ("product", 1, ["NO"])), 422, "nothing_to_spread")
        # After an edit that waits, only the worker knows.
        where = ("product", 1, ["I1"])
        assert (await plan.post("set_total", 0, where)).status_code == 202
        assert (await plan.post("scale", 2, where)).status_code == 202
        assert (await plan.post("scale", 2, ("product", 1, ["I2"]))).status_code == 202
        await plan.apply()
        plan.expect("set_total", 0, where)
        plan.expect("scale", 2, ("product", 1, ["I2"]))
        await plan.check()
        last, failed, first = (await plan.ask("GET", "/adjustments")).json()["items"]
        assert [one["status"] for one in (first, failed, last)] == ["applied", "failed", "applied"]
        assert (failed["error_code"], failed["series"], failed["delta"]) == ("nothing_to_spread", None, None)

        for body, code in (
            ({"first": "1999-01-01", "last": "1999-02-01"}, "invalid_adjustment"),
            ({"demand_type": "shipment"}, "invalid_grid_query"),
            ({"base_seq": 9}, "invalid_adjustment"),
            ({"scope": levels(("product", 8, ["PR8-0", None]))}, "invalid_adjustment"),
        ):
            refused(await plan.post("scale", 2, **body), 422, code)

    grid(scenario)


def test_the_preview_says_what_the_edit_does(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan, where = await Plan.new(g), ("location", 2, ["LO2-0"])
        await plan.edit("set_total", 0, ("location", 1, ["L0"]))
        await plan.edit("scale", 2, ("product", 1, ["I5"]))
        await plan.edit("scale", 2, ("location", 1, ["L2"]))  # elsewhere
        before = await plan.consensus("location", 1)
        found = (await plan.preview("delta", 500, where)).json()
        cells = plan.cells(where)
        assert found["before"] == pytest.approx(sum(plan.numbers[row][week] for row, week in cells))
        assert found["after"] == pytest.approx(found["before"] + 500)
        assert found["statistical"] == sum(row * 10 + week + 1 for row, week in cells)
        zero = len(plan.cells(("location", 1, ["L0"]))) // HORIZON
        assert (found["series"], found["series_at_zero"], found["seq"]) == (len(cells) // HORIZON, zero, 3)
        assert found["series_changed"] == found["series"] - zero and found["basis"] == "consensus"
        assert [one["seq"] for one in found["others"]] == [2, 1]
        assert await plan.consensus("location", 1) == before and await plan.seq() == 3
        edit = await plan.edit("delta", 500, where, base_seq=found["seq"])
        assert (edit["series"], edit["delta"]) == (found["series_changed"], pytest.approx(500))
        await plan.check()

    grid(scenario)


def test_a_stale_total_is_refused_with_the_current_one(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan, inside = await Plan.new(g), ("product", 1, ["I0"])
        await plan.edit("scale", 2, inside, last=WEEKS[1].isoformat())
        above = ("product", 4, [node("product", "I0", 4)])
        found = refused(await plan.post("set_total", 10, above, base_seq=0), 409, "adjustment_stale")
        assert found["current"] == pytest.approx(sum(plan.numbers[row][week] for row, week in plan.cells(above)))
        assert (found["seq"], [one["seq"] for one in found["adjustments"]]) == (1, [1])
        assert found["adjustments"][0]["created_by"]
        # Another item, other weeks, another branch, or a base that has seen it.
        await plan.edit("set_total", 10, ("product", 1, ["I1"]), base_seq=0)
        await plan.edit("set_total", 10, inside, first=WEEKS[2].isoformat(), base_seq=0)
        await plan.edit("set_total", 10, ("product", 2, ["PR2-2"]), base_seq=0)
        await plan.edit("set_total", 10, ("product", 2, [None]), base_seq=0)
        refused(await plan.post("set_total", 10, ("location", 1, ["L0"]), base_seq=0), 409, "adjustment_stale")
        await plan.edit("set_total", 10, above, base_seq=5)
        await plan.check()

    grid(scenario)


def test_two_edits_at_once_cannot_both_pass(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await Plan.new(g)
        where = ("product", 1, ["I0"])
        answers = await asyncio.gather(*(plan.post("set_total", 10 + n, where, base_seq=0) for n in range(5)))
        assert sorted(answer.status_code for answer in answers) == [202, 409, 409, 409, 409]
        answers = await asyncio.gather(*(plan.post("scale", 2, where, base_seq=0) for _ in range(5)))
        assert sorted(answer.json()["seq"] for answer in answers) == [2, 3, 4, 5, 6]
        # A repeated request is one edit.
        twice = [await plan.post("scale", 3, where, base_seq=0, key="again") for _ in range(2)]
        assert twice[0].json() == twice[1].json() and twice[0].status_code == 202
        assert len((await plan.ask("GET", "/adjustments")).json()["items"]) == 7

    grid(scenario)


def test_a_relative_edit_applies_on_top_and_reports_the_change(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan, where = await Plan.new(g), ("customer", 1, ["C0"])
        await plan.edit("set_total", 9000, where)
        made = await plan.post("scale", 1.1, ("channel", 1, ["H0"]), base_seq=0)
        assert (made.status_code, made.json()["status"]) == (202, "pending")
        assert [one["seq"] for one in made.json()["unseen"]] == [1]
        waiting = (await g.query([("product", 8)], plan.id)).json()
        assert (waiting["seq"], waiting["pending"]) == (1, True)
        await plan.apply()
        plan.expect("scale", 1.1, ("channel", 1, ["H0"]))
        await plan.check()

    grid(scenario)


def test_a_worker_that_stops_half_way_adds_nothing_twice(grid: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario(g: Grid) -> None:
        plan = await Plan.new(g)
        assert (await plan.post("scale", 2, ("product", 1, ["I0"]))).status_code == 202
        assert (await plan.post("delta", 50, ("product", 1, ["I0"]))).status_code == 202
        real = ClickHouse.insert

        async def lost(self: ClickHouse, *args: Any, **options: Any) -> None:  # noqa: ANN401
            await real(self, *args, **options)
            raise ClickHouseError(-1, "ReadTimeout")

        monkeypatch.setattr(ClickHouse, "insert", lost)
        with pytest.raises(ClickHouseError):  # its rows are there, and nothing says so
            await plan.apply()
        monkeypatch.setattr(ClickHouse, "insert", real)
        rows = (await g.query([("product", 1)], plan.id)).json()["rows"]
        assert [row["consensus"] for row in rows] == [row["values"] for row in rows]
        await asyncio.gather(plan.apply(), plan.apply(), return_exceptions=True)
        await plan.apply()
        plan.expect("scale", 2, ("product", 1, ["I0"]))
        plan.expect("delta", 50, ("product", 1, ["I0"]))
        await plan.check()

        async def broken(self: ClickHouse, *_: Any, **__: Any) -> None:  # noqa: ANN401
            raise ClickHouseError(241, "MEMORY_LIMIT_EXCEEDED")

        monkeypatch.setattr(ClickHouse, "insert", broken)
        assert (await plan.post("scale", 5, ("product", 1, ["I0"]))).status_code == 202
        await plan.apply()
        monkeypatch.setattr(ClickHouse, "insert", real)
        assert (await plan.ask("GET", "/adjustments")).json()["items"][0]["error_code"] == "not_applied"
        await plan.edit("scale", 1.5, ("product", 1, ["I0"]))
        await plan.check()

    grid(scenario)


def test_a_worker_applies_what_the_route_asked_for(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await Plan.new(g)
        async with g.worker(), asyncio.timeout(60):
            assert (await plan.post("scale", 2, ("product", 1, ["I0"]))).status_code == 202
            while await plan.seq() == 0:
                await asyncio.sleep(0.2)
        plan.expect("scale", 2, ("product", 1, ["I0"]))
        await plan.check(("product", 1))

    grid(scenario)


def test_only_a_draft_is_edited(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await Plan.new(g)
        assert (await plan.post("scale", 2)).status_code == 202

        async def move(to: str, role: str) -> httpx.Response:
            headers = g.api.caller(g.acme, (role,)) | {"If-Match": "*"}
            return await g.api.http.post(f"/v1/plan-versions/{plan.id}:{to}", headers=headers)

        waiting = await move("submit", PLANNER)
        refused(waiting, 409, "adjustments_pending")
        assert waiting.headers["retry-after"] == "3"
        await plan.apply()
        plan.expect("scale", 2)
        assert (await move("submit", PLANNER)).status_code == 200
        for to in ("reopen", "submit", "publish", "freeze"):
            if to != "submit":
                refused(await plan.post("scale", 2), 409, "plan_version_wrong_state")
                refused(await plan.preview("scale", 2), 409, "plan_version_wrong_state")
            assert (await move(to, PLANNER if to == "submit" else APPROVER)).status_code == 200
            if to == "reopen":
                await plan.edit("scale", 2)
        refused(await plan.post("scale", 2), 409, "plan_version_wrong_state")
        await plan.check(("product", 1))

        for role in ("viewer", APPROVER, "contributor"):
            assert (await plan.ask("POST", "/adjustments:preview", role, json={})).status_code == 403
            assert (await plan.ask("POST", "/adjustments", role, json={})).status_code == 403
        assert (await plan.ask("GET", "/adjustments", "viewer")).status_code == 200
        gone = await g.ask("GET", f"/plan-versions/{plan.id}/adjustments", PLANNER, tenant=g.other)
        refused(gone, 404, "plan_version_not_found")

    grid(scenario)


def test_the_database_keeps_the_log_as_it_was_written(grid: Run, file_stack: Any) -> None:  # noqa: ANN401
    async def scenario(g: Grid) -> None:
        plan = await Plan.new(g)
        assert (await plan.post("scale", 2)).status_code == 202
        row = "SELECT * FROM planning.adjustments WHERE plan_version_id = $1"
        before = await g.admin.fetchrow(row, uuid.UUID(plan.id))
        columns = "tenant_id, plan_version_id, operation, value, scope, first_period, last_period, reason, created_by"
        copy = (
            f"INSERT INTO planning.adjustments (id, seq, base_seq, {columns}) SELECT gen_random_uuid(), "  # noqa: S608
            f"{{seq}}, 0, {columns} FROM planning.adjustments WHERE plan_version_id = '{plan.id}' LIMIT 1"
        )
        update = f"UPDATE planning.adjustments SET {{}} WHERE plan_version_id = '{plan.id}'"  # noqa: S608
        denied, broken = asyncpg.InsufficientPrivilegeError, asyncpg.CheckViolationError
        for role, statement, error in (
            (API, copy.format(seq=3), broken),  # a gap
            (API, update.format("value = 3"), denied),
            (API, update.format("status = 'applied', series = 1, delta = 1, ended_at = now()"), denied),
            (WORKER, update.format("value = 3"), denied),
            (WORKER, copy.format(seq=2), denied),
            (WORKER, f"DELETE FROM planning.adjustments WHERE plan_version_id = '{plan.id}'", denied),  # noqa: S608
        ):
            connection = await connect_as(role, file_stack.database)
            try:
                async with connection.transaction():
                    await connection.execute("SELECT set_config('app.tenant_id', $1, true)", str(g.acme.tenant_id))
                    with pytest.raises(error):
                        async with connection.transaction():
                            await connection.execute(statement)
            finally:
                await connection.close()
        with pytest.raises(broken):
            await g.admin.execute(update.format("value = 3"))
        assert await g.admin.fetchrow(row, uuid.UUID(plan.id)) == before
        await plan.apply()
        with pytest.raises(broken):
            await g.admin.execute(update.format("status = 'failed', error_code = 'x'"))
        audited = "SELECT count(*) FROM audit.events WHERE action = 'plan_version.adjusted' AND target_id = $1"
        assert await g.admin.fetchval(audited, plan.id) == 1

    grid(scenario)


def test_an_edit_is_of_one_demand_type(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await Plan.new(g)
        # Its run replaces the published one, so this test is the last.
        plan.id = await g.plan(await g.run(demand_types=("order", "shipment")))
        await g.load(plan.id)

        async def total(kind: str, measure: str) -> float:
            answer = await g.query([("product", 8)], plan.id, demand_type=kind)
            return sum(sum(row[measure]) for row in answer.json()["rows"])

        refused(await plan.post("scale", 2), 422, "demand_type_required")
        refused(await plan.preview("scale", 2), 422, "demand_type_required")
        shipped = await total("shipment", "values")
        assert (await plan.post("set_total", 5000, demand_type="order")).status_code == 202
        # Not over an edit of the same type; an edit of the other is no obstacle.
        stale = await plan.post("set_total", 1, demand_type="order", base_seq=0)
        refused(stale, 409, "adjustment_stale")
        made = await plan.post("set_total", 2 * shipped, demand_type="shipment", base_seq=0)
        assert (made.status_code, made.json()["demand_type"]) == (202, "shipment")
        await plan.apply()
        assert await total("order", "consensus") == pytest.approx(5000)
        assert await total("shipment", "consensus") == pytest.approx(2 * shipped)
        assert await total("shipment", "values") == shipped

    grid(scenario)
