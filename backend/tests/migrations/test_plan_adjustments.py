"""The edits of a plan version (issues #431 and #31, ADR-0025), through the API, in PostgreSQL and in ClickHouse: the
plan of `test_plan_grid.py`, whose every number is known, edited here and in Python side by side. Run `make up` first,
then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import random
import uuid
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterator
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import date, timedelta
from functools import partial
from itertools import product as every
from typing import Any

import asyncpg
import httpx
import pytest
import test_plan_grid
from local_database import connect_as
from test_forecast_runs import HORIZON
from test_plan_grid import KEYS, LEVELS, UNPLACED, WEEKS, Grid, build, node, series

from horizon.core.clickhouse import RETRYABLE, ClickHouse, ClickHouseError
from horizon.core.clickhouse import Serving as CoreServing
from horizon.core.db_roles import API, WORKER
from horizon.modules.planning.application.apply_edits import apply_edits, replay_edits
from horizon.modules.planning.domain import edits as rules
from horizon.modules.planning.infrastructure import edit_reads
from horizon.modules.planning.infrastructure.grid_reads import added_parts

pytestmark = [pytest.mark.integration, pytest.mark.slow]

PLANNER, APPROVER = "demand-planner", "approver"
Numbers = list[list[float]]  # by series, by week
Shown = list[dict[str | None, list[float]]]  # by level asked for, by code, by week


@dataclass
class Plan:
    """A draft of the grid's run, and what its numbers have to be."""

    grid: Grid
    id: str
    numbers: Numbers = field(default_factory=list)
    added: dict[int, Numbers] = field(default_factory=dict)  # by edit, what it adds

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
        before = [list(row) for row in self.numbers]
        self.expect(operation, value, *scope, first=body.get("first"), last=body.get("last"))
        self.added[made.json()["seq"]] = minus(self.numbers, before)
        (edit,) = (await self.ask("GET", "/adjustments", params={"limit": 1})).json()["items"]
        assert edit["status"] == "applied", edit
        return edit  # type: ignore[no-any-return]

    async def ask_undo(self, edit: dict[str, Any], *roles: str, key: str = "") -> httpx.Response:
        path, headers = f"/adjustments/{edit['id']}:undo", self.grid.api.caller(self.grid.acme, roles or (PLANNER,))
        headers |= {"Idempotency-Key": key} if key else {}
        url = f"/v1/plan-versions/{self.id}{path}"
        return await self.grid.api.http.post(url, headers=headers, json={"reason": "A mistake"})

    async def undo(self, edit: dict[str, Any]) -> dict[str, Any]:
        """Undo an edit, apply that, and take the same from `numbers`."""
        made = await self.ask_undo(edit)
        assert made.status_code == 202, made.text
        return await self.undone(edit, made.json())

    async def undone(self, edit: dict[str, Any], made: dict[str, Any]) -> dict[str, Any]:
        await self.apply()
        seq = made["seq"]
        self.added[seq] = minus([[0.0] * HORIZON for _ in self.numbers], self.added[edit["seq"]])
        self.numbers = minus(self.numbers, self.added[edit["seq"]])
        (undo,) = (await self.ask("GET", "/adjustments", params={"limit": 1})).json()["items"]
        assert (undo["seq"], undo["status"], undo["undoes"]) == (seq, "applied", edit["seq"]), undo
        return undo  # type: ignore[no-any-return]

    async def everything(self) -> Shown:
        return [await self.consensus(name, level) for name in KEYS for level in (1, 3, 8)]

    async def folds(self) -> list[int]:
        query = "SELECT seq FROM planning.adjustment_folds WHERE plan_version_id = $1 ORDER BY seq"
        return [row["seq"] for row in await self.grid.admin.fetch(query, uuid.UUID(self.id))]

    async def lose(self, table: str, where: str = "1") -> None:
        s = self.grid.serving
        for one in (table, f"{table}_by_code"):  # its rows may be in both
            await s.clickhouse.execute(
                s.admin,
                f"DELETE FROM {one} WHERE plan_version_id = {{version:UUID}} AND {where}",  # noqa: S608
                {"version": uuid.UUID(self.id)},
            )

    async def held(self) -> dict[tuple[str, int], int]:
        """The rows that ClickHouse has of each edit and fold."""
        s = self.grid.serving
        found = {}
        for table in ("plan_edits", "plan_folds"):
            sql = f"SELECT seq, count() AS n FROM {table}_all WHERE plan_version_id = {{version:UUID}} GROUP BY seq"  # noqa: S608
            for row in await s.clickhouse.query(s.admin, sql, {"version": uuid.UUID(self.id)}):
                found[table, int(str(row["seq"]))] = int(str(row["n"]))
        return found

    async def replay(self) -> None:
        g = self.grid
        s = g.serving
        await replay_edits(g.work, s.clickhouse, s.identities, g.acme, uuid.UUID(self.id))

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

    async def from_forecast(self, value: float, *scope: Any) -> dict[str, Any]:  # noqa: ANN401
        """Set the total of a scope that is at zero."""
        before = [list(row) for row in self.numbers]
        for row, week in self.cells(*scope):
            self.numbers[row][week] = float(row * 10 + week + 1)
        self.expect("set_total", value, *scope)
        made = await self.post("set_total", value, *scope)
        assert made.status_code == 202, made.text
        await self.apply()
        self.added[made.json()["seq"]] = minus(self.numbers, before)
        return made.json()  # type: ignore[no-any-return]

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


def minus(numbers: Numbers, taken: Numbers) -> Numbers:
    return [[one - other for one, other in zip(*rows, strict=True)] for rows in zip(numbers, taken, strict=True)]


def same(found: Shown, wanted: Shown) -> bool:
    """To the last digits of a float: ClickHouse adds in any order, so two reads of the same rows may differ there."""
    return all(
        set(one) == set(other) and all(one[code] == pytest.approx(other[code], rel=1e-12, abs=1.1e-6) for code in one)
        for one, other in zip(found, wanted, strict=True)
    )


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


def test_an_undo_gives_back_what_was_there(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan, item = await Plan.new(g), ("product", 1, ["I2"])
        await plan.edit("scale", 1.37, ("location", 2, ["LO2-0"]))
        for operation, value, where, periods in (
            ("scale", 0.1, ("product", 3, ["PR3-0"]), {}),
            ("delta", 123.4, ("channel", 1, ["H1"]), {"first": WEEKS[2].isoformat()}),
            ("set_total", 0, item, {}),
            ("set_total", 1e9, ("customer", 1, ["C0"]), {}),
        ):
            before = await plan.everything()
            edit = await plan.edit(operation, value, where, **periods)
            after = await plan.everything()
            assert not same(after, before)
            undo = await plan.undo(edit)
            assert same(await plan.everything(), before)
            assert (undo["operation"], undo["series"], undo["delta"]) == ("undo", edit["series"], -edit["delta"])
            assert [undo[name] for name in ("scope", "first", "last")] == [edit[n] for n in ("scope", "first", "last")]
            # An undo can be undone, and that too.
            again = await plan.undo(undo)
            assert same(await plan.everything(), after)
            await plan.undo(again)
            assert same(await plan.everything(), before)
        # What an undo leaves behind is zero to the next edit, and not proportions to spread by.
        await plan.edit("set_total", 0, item)
        await plan.undo(await plan.from_forecast(1e13, item))
        found = (await plan.preview("set_total", 100, item)).json()
        assert (found["before"], found["basis"]) == (0, "statistical")
        audited = (
            "SELECT details->>'undoes' FROM audit.events WHERE action = 'plan_version.adjusted' AND target_id = $1"
        )
        assert "2" in [row[0] for row in await g.admin.fetch(audited, plan.id)]

    grid(scenario)


def test_an_edit_with_later_ones_on_it_is_not_undone(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan, inside = await Plan.new(g), ("product", 1, ["I0"])
        start = await plan.everything()
        first = await plan.edit("scale", 2, inside)
        above = await plan.edit("scale", 0.1, ("product", 4, [node("product", "I0", 4)]))
        await plan.edit("scale", 3, ("product", 1, ["I7"]), first=WEEKS[1].isoformat())
        aside = await plan.edit("scale", 5, inside, first=WEEKS[1].isoformat())
        found = refused(await plan.ask_undo(first), 409, "adjustment_built_on")
        assert [one["seq"] for one in found["adjustments"]] == [4, 2]  # the newest first, and not the one elsewhere
        assert found["adjustments"][1]["created_by"] and await plan.seq() == 4
        assert [one["seq"] for one in refused(await plan.ask_undo(above), 409, "adjustment_built_on")["adjustments"]]

        await plan.undo(aside)
        assert (await plan.ask_undo(above)).status_code == 409  # the third, on one item under it
        elsewhere = (await plan.ask("GET", "/adjustments")).json()["items"][-3]
        await plan.undo(elsewhere)
        made = await plan.ask_undo(above, key="once")
        assert made.status_code == 202 and (await plan.ask_undo(above, key="once")).json() == made.json()
        waiting = await plan.ask_undo(first)
        refused(waiting, 409, "adjustments_pending")
        assert waiting.headers["retry-after"] == "3"
        await plan.apply()
        plan.numbers = minus(plan.numbers, plan.added[2])
        last = await plan.undo(first)
        assert same(await plan.everything(), start)
        await plan.check()

        # Undone once; and an undo is not undone over what came after it.
        assert [
            one["seq"] for one in refused(await plan.ask_undo(first), 409, "adjustment_built_on")["adjustments"]
        ] == [last["seq"]]
        found = refused(await plan.ask_undo(made.json()), 409, "adjustment_built_on")
        assert [one["seq"] for one in found["adjustments"]] == [last["seq"]]

    grid(scenario)


def test_what_cannot_be_undone(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan, where = await Plan.new(g), ("product", 1, ["I1"])
        zeroed = await plan.edit("set_total", 0, where)
        assert (await plan.post("set_total", 5, ("product", 1, ["I2"]))).status_code == 202
        refused(
            await plan.ask_undo((await plan.ask("GET", "/adjustments")).json()["items"][0]), 409, "adjustments_pending"
        )
        await plan.apply()
        # One that failed changed nothing.
        assert (await plan.post("set_total", 0, ("product", 1, ["I3"]))).status_code == 202
        assert (await plan.post("scale", 2, ("product", 1, ["I3"]))).status_code == 202
        await plan.apply()
        failed = (await plan.ask("GET", "/adjustments")).json()["items"][0]
        assert failed["status"] == "failed"
        refused(await plan.ask_undo(failed), 422, "invalid_adjustment")
        refused(await plan.ask_undo({"id": uuid.uuid4()}), 404, "adjustment_not_found")
        other = await Plan.new(g)
        refused(await other.ask_undo(zeroed), 404, "adjustment_not_found")
        for role in ("viewer", APPROVER, "contributor"):
            assert (await plan.ask_undo(zeroed, role)).status_code == 403
        path = f"/plan-versions/{plan.id}/adjustments/{zeroed['id']}:undo"
        gone = await g.ask("POST", path, PLANNER, tenant=g.other, json={"reason": "Not mine"})
        refused(gone, 404, "plan_version_not_found")
        # `undo` is asked for by its own route.
        assert (await plan.post("undo", 1, where)).status_code == 422
        headers = g.api.caller(g.acme, (PLANNER,)) | {"If-Match": "*"}
        assert (await g.api.http.post(f"/v1/plan-versions/{plan.id}:submit", headers=headers)).status_code == 200
        refused(await plan.ask_undo(zeroed), 409, "plan_version_wrong_state")

    grid(scenario)


def cut(monkeypatch: pytest.MonkeyPatch, most: int) -> None:
    """Slices of about `most` series."""
    monkeypatch.setattr(edit_reads, "SLICE_CELLS", most * HORIZON)


# An item has 9 or 10 series: cut inside, two items each, one slice; and two items each in the tables ordered by a hash.
@pytest.mark.parametrize(("most", "by_code"), [(3, True), (20, True), (10**6, True), (20, False)])
def test_an_edit_in_slices_is_the_same_edit(
    grid: Run, monkeypatch: pytest.MonkeyPatch, most: int, by_code: bool
) -> None:
    cut(monkeypatch, most)
    monkeypatch.setattr(rules, "FOLD_ROWS", 1)

    async def scenario(g: Grid) -> None:
        monkeypatch.setattr(g.serving.clickhouse, "by_code", by_code)
        plan, inserted = await Plan.new(g), 0
        real = ClickHouse.insert

        async def counted(self: ClickHouse, *args: Any, **options: Any) -> None:  # noqa: ANN401
            nonlocal inserted
            inserted += 1
            await real(self, *args, **options)

        monkeypatch.setattr(ClickHouse, "insert", counted)
        await plan.edit("scale", 1.5)
        slices = {3: 32, 20: 5, 10**6: 1}[most]
        assert slices // 2 <= inserted / 2 <= slices * 2, inserted  # the edit and its fold
        await plan.check()
        monkeypatch.setattr(ClickHouse, "insert", real)
        await plan.edit("set_total", 9000, ("product", 2, ["PR2-1"]), first=WEEKS[1].isoformat())
        await plan.edit("delta", 300, ("location", 1, ["L1"]), ("customer", 1, ["C0"]))
        last = await plan.edit("scale", 0, ("product", 1, [UNPLACED]))
        await plan.check()
        await plan.undo(last)
        await plan.edit("scale", 0, ("product", 1, ["I3"]))
        await plan.from_forecast(700, ("product", 1, ["I3"]))
        await plan.check()
        assert len(await plan.folds()) >= 2

    grid(scenario)


def test_a_large_series_brought_to_zero_is_at_zero(grid: Run) -> None:
    """Week by week, each an edit that is small beside it: what rounding leaves of its sum is not something to sell."""

    async def scenario(g: Grid) -> None:
        s, run, version, weeks, many = g.serving, uuid.uuid4(), uuid.uuid4(), 52, 400
        week = "(cityHash64(number, {}) % 1000000007) / 977"  # about 5e5
        series = "toUUID(getSetting('SQL_tenant_id')), {of:UUID}, %s number, toString(number), '', '', '', '', "
        batch = await s.identities.batch(g.acme.tenant_id)
        await s.clickhouse.execute(
            batch,
            f"INSERT INTO forecast_series_by_code SELECT {series % "toDate('2026-01-01'), 'test',"} 1, "  # noqa: S608
            f"toDate('2026-01-05'), {weeks}, arrayMap(w -> {week.format('w')}, range({weeks})) FROM numbers({many})",
            {"of": run},
        )
        await s.clickhouse.execute(
            batch,
            f"INSERT INTO plan_edits_by_code SELECT {series % 'toUInt32(seq + 1),'} "  # noqa: S608
            f"arrayMap(w -> if(w = {weeks - 1} - seq, 0 - {week.format('w')}, 0.), range({weeks})) "
            f"FROM (SELECT one % {many} AS number, intDiv(one, {many}) AS seq "
            f"FROM (SELECT number AS one FROM numbers({many * weeks})))",
            {"of": version},
        )
        done = rules.Progress(seq=weeks, last=weeks, largest=1e6)
        numbers = edit_reads.Numbers(version, run, {}, weeks, done, "forecast_series_by_code")
        first = date(2026, 1, 5)
        change = rules.Change(rules.Operation.SET_TOTAL, 1, (), first, first + timedelta(weeks=weeks - 1), None)
        ask = partial(CoreServing(s.clickhouse, s.identities).query, g.acme)
        (part,) = await edit_reads.read_slices(ask, numbers, change)
        found = await edit_reads.read_totals(ask, numbers, change, rules.Span(0, weeks), part)
        assert (found.series, found.selling, found.current, found.forecast) == (many, 0, 0, many)

    grid(scenario)


def test_a_worker_that_stops_between_slices_adds_nothing_twice(grid: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    cut(monkeypatch, 20)
    monkeypatch.setattr(rules, "FOLD_ROWS", 1)
    real = ClickHouse.insert

    async def scenario(g: Grid) -> None:
        plan, stops = await Plan.new(g), 0

        async def applied() -> None:
            """Apply with a worker that stops after each of its inserts, whose answer it never gets."""
            nonlocal stops

            async def lost(self: ClickHouse, *args: Any, **options: Any) -> None:  # noqa: ANN401
                await real(self, *args, **options)
                raise ClickHouseError(-1, "ReadTimeout")

            before, seq = await plan.everything(), await plan.seq()
            monkeypatch.setattr(ClickHouse, "insert", lost)
            for _ in range(200):
                try:
                    await plan.apply()
                    break
                except ClickHouseError:
                    stops += 1
                    now = await plan.seq()
                    if now == seq and stops % 5 == 1:  # some of its rows are there, and no read has them
                        assert same(await plan.everything(), before)
                        export = await plan.ask("POST", "/exports", json={"format": "csv"})
                        refused(export, 409, "adjustments_pending")
            else:
                raise AssertionError("it never ended")
            monkeypatch.setattr(ClickHouse, "insert", real)

        assert (await plan.post("scale", 1.5)).status_code == 202
        await applied()
        plan.expect("scale", 1.5)
        await plan.check()
        (edit,) = (await plan.ask("GET", "/adjustments")).json()["items"]
        assert (await plan.ask_undo(edit)).status_code == 202
        await applied()
        plan.expect("scale", 1 / 1.5)
        await plan.check()
        assert await plan.folds() == [1, 2]
        assert stops >= 4 * 4, stops  # two edits and two folds
        rows = await plan.held()
        assert rows == {("plan_edits", 1): len(series()), ("plan_edits", 2): len(series())} | {
            ("plan_folds", 1): len(series()),
            ("plan_folds", 2): len(series()),
        }

    grid(scenario)


def test_a_slice_with_other_rows_fails_the_edit(grid: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    cut(monkeypatch, 20)
    real = ClickHouse.insert

    async def scenario(g: Grid) -> None:
        plan = await Plan.new(g)
        assert (await plan.post("scale", 2)).status_code == 202

        async def twice(self: ClickHouse, who: Any, sql: str, body: Any, params: Any, settings: Any) -> None:  # noqa: ANN401
            await real(self, who, sql, body, params, settings)
            await real(self, who, sql, body, params, settings | {"insert_deduplication_token": str(uuid.uuid4())})

        monkeypatch.setattr(ClickHouse, "insert", twice)
        await plan.apply()
        monkeypatch.setattr(ClickHouse, "insert", real)
        (edit,) = (await plan.ask("GET", "/adjustments")).json()["items"]
        assert (edit["status"], edit["error_code"]) == ("failed", "not_applied")
        await plan.edit("scale", 3)
        await plan.check()

    grid(scenario)


def test_two_workers_at_once_add_an_edit_once(grid: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    cut(monkeypatch, 20)
    real = ClickHouse.insert

    async def scenario(g: Grid) -> None:
        plan, late = await Plan.new(g), []
        assert (await plan.post("scale", 2)).status_code == 202

        async def kept(self: ClickHouse, *args: Any, **options: Any) -> None:  # noqa: ANN401
            late.append((self, args, options))
            if len(late) == 4:
                raise ClickHouseError(-1, "ReadTimeout")

        monkeypatch.setattr(ClickHouse, "insert", kept)
        with pytest.raises(ClickHouseError):
            await plan.apply()
        monkeypatch.setattr(ClickHouse, "insert", real)
        await plan.apply()
        plan.expect("scale", 2)
        for client, args, options in late:  # it ends after the other worker recorded the edit
            await real(client, *args, **options)
        await plan.check()
        assert (await plan.held())["plan_edits", 1] == len(series())

    grid(scenario)


def test_a_replay_reads_from_the_last_fold(grid: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    cut(monkeypatch, 20)
    monkeypatch.setattr(rules, "FOLD_ROWS", 1)

    async def scenario(g: Grid) -> None:
        plan = await Plan.new(g)
        for value in (1.1, 1.2, 1.3, 1.4, 1.5, 1.6):
            await plan.edit("scale", value)
        folds, before = await plan.folds(), await plan.everything()
        assert folds == [1, 2, 3, 4, 5, 6]
        await plan.lose("plan_edits")
        await plan.lose("plan_folds")
        read: list[tuple[int, int]] = []
        real = added_parts

        def seen(applied: Any, params: Any) -> Any:  # noqa: ANN401
            read.append((applied.progress.folded, applied.progress.seq))
            return real(applied, params)

        monkeypatch.setattr(edit_reads, "added_parts", seen)
        await plan.replay()
        assert max(seq for _, seq in read) == 6
        assert all(seq - folded <= 1 for folded, seq in read), read
        assert await plan.held() == {
            (table, seq): len(series()) for table in ("plan_edits", "plan_folds") for seq in folds
        }
        assert same(await plan.everything(), before)
        # A slice of an edit and one of a fold are put back alone, and what is there is not worked out again.
        await plan.lose("plan_edits", "seq = 4 AND item_code <= 'I0'")
        await plan.lose("plan_folds", "seq = 6 AND item_code >= 'I7'")
        read.clear()
        await plan.replay()
        assert {seq for _, seq in read} == {3, 6}
        assert same(await plan.everything(), before)
        read.clear()
        await plan.replay()
        assert not read

    grid(scenario)


@pytest.mark.parametrize("folded", [False, True])
def test_replaying_the_events_gives_the_same_plan(grid: Run, monkeypatch: pytest.MonkeyPatch, folded: bool) -> None:
    monkeypatch.setattr(rules, "FOLD_ROWS", 1 if folded else 10**9)

    async def scenario(g: Grid) -> None:
        plan, chance = await Plan.new(g), random.Random(31 + folded)  # noqa: S311 - a repeatable test
        made: list[dict[str, Any]] = []
        undone = kept = 0
        for _ in range(24):
            if made and chance.random() < 0.4:
                edit = made[-1] if chance.random() < 0.6 else chance.choice(made)
                later = (await plan.ask_undo(edit)).json()
                if later.get("code") != "adjustment_built_on":
                    made.append(await plan.undone(edit, later))
                    undone += 1
                else:
                    kept += 1
                continue
            hierarchy, level = chance.choice(sorted(KEYS)), chance.choice([1, 2, 5])
            code = chance.choice(sorted(code for code in plan.sums(hierarchy, level) if code is not None))
            operation = chance.choice(["set_total", "delta", "scale"])
            value = {"set_total": 4000.0, "delta": 250.5, "scale": 0.6}[operation]
            first = chance.randrange(HORIZON)
            made.append(await plan.edit(operation, value, (hierarchy, level, [code]), first=WEEKS[first].isoformat()))
        await plan.check()
        assert undone >= 3 and kept and bool(await plan.folds()) == folded

        before = await plan.everything()
        for some in ("seq % 3 = 0", "1"):
            await plan.lose("plan_edits", some)
            await plan.lose("plan_folds")
            assert not same(await plan.everything(), before)
            await plan.replay()
            assert same(await plan.everything(), before)
        await plan.replay()  # nothing was lost
        assert same(await plan.everything(), before)
        await plan.undo(made[-1])
        await plan.check()

    grid(scenario)


def test_many_edits_are_folded(grid: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rules, "FOLD_ROWS", len(series()))

    async def scenario(g: Grid) -> None:
        plan, item = await Plan.new(g), ("product", 1, ["I0"])
        small = await plan.edit("scale", 2, item)
        assert await plan.folds() == []
        assert (await plan.post("scale", 2, ("product", 1, ["NO"]))).status_code == 422
        await plan.edit("scale", 1.5)
        assert await plan.folds() == [2]
        # A read takes the fold and not the rows that are in it.
        kept = await plan.everything()
        await plan.lose("plan_edits")
        assert same(await plan.everything(), kept)
        await plan.replay()
        await plan.edit("delta", 70, item)
        assert await plan.folds() == [2]
        refused(await plan.ask_undo(small), 409, "adjustment_built_on")
        await plan.check()

        # A fold that fails is no fault of the edits; one that may be had later is asked for again.
        real = ClickHouse.insert

        def failing(code: int) -> Callable[..., Awaitable[None]]:
            async def insert(self: ClickHouse, who: Any, sql: str, *args: Any, **options: Any) -> None:  # noqa: ANN401
                if "plan_folds" in sql:
                    raise ClickHouseError(code, "TEST")
                await real(self, who, sql, *args, **options)

            return insert

        monkeypatch.setattr(ClickHouse, "insert", failing(241))
        whole = await plan.edit("scale", 1.1)
        assert await plan.folds() == [2]
        await plan.check()
        monkeypatch.setattr(ClickHouse, "insert", failing(202))
        with pytest.raises(ClickHouseError):
            await plan.apply()
        monkeypatch.setattr(ClickHouse, "insert", real)
        await plan.apply()
        assert await plan.folds() == [2, 4]
        await plan.check()
        # What is in a fold is undone as anything else, and the next fold starts from the last one.
        await plan.undo(whole)
        await plan.edit("scale", 0.9, item)
        assert await plan.folds() == [2, 4, 6]
        await plan.check()

        # Two workers at once, with an edit to apply and a fold to make.
        for value in (1.2, 1.3):
            assert (await plan.post("scale", value)).status_code == 202
            plan.expect("scale", value)
        for ended in await asyncio.gather(plan.apply(), plan.apply(), return_exceptions=True):
            assert ended is None or (isinstance(ended, ClickHouseError) and ended.code in RETRYABLE), ended
        await plan.apply()
        assert (await plan.folds())[-1] == 8
        await plan.check()

    grid(scenario)


def test_an_edit_is_of_one_demand_type(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await Plan.new(g)
        # Its run replaces the published one, so this test and the next, which has its own, are the last.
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


def test_the_series_without_a_customer_are_edited(grid: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario(g: Grid) -> None:
        rows = test_plan_grid.forecast_rows()
        for row in rows:
            row["customer_code"] = None if row["customer_code"] == "C1" else row["customer_code"]
        monkeypatch.setattr(test_plan_grid, "forecast_rows", lambda _: rows)
        plan = Plan(g, await g.plan(await g.run()))
        await g.load(plan.id)
        before = await plan.consensus("customer", 1)
        assert set(before) == {"C0", None}
        nobody = ("customer", 1, [None])
        preview = (await plan.preview("set_total", 500, nobody)).json()
        assert (preview["before"], preview["after"]) == (pytest.approx(sum(before[None])), 500)
        assert (await plan.post("set_total", 500, nobody)).status_code == 202
        await plan.apply()
        after = await plan.consensus("customer", 1)
        assert sum(after[None]) == pytest.approx(500) and after["C0"] == pytest.approx(before["C0"])
        # An edit of a customer is elsewhere; one of everything is not.
        elsewhere = await plan.post("set_total", 7, ("customer", 1, ["C0"]), base_seq=0)
        assert elsewhere.status_code == 202, elsewhere.text
        refused(await plan.post("set_total", 7, nobody, base_seq=0), 409, "adjustment_stale")
        refused(await plan.post("set_total", 7, ("customer", 1, ["C0", None])), 422, "invalid_adjustment")

    grid(scenario)
