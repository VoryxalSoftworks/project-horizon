"""A plan's numbers in metric queries (issue #563), through the API and from ClickHouse: the plan of
`test_plan_grid.py`, whose grid is the number to equal. Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterator
from contextlib import AsyncExitStack
from dataclasses import replace
from datetime import timedelta
from functools import partial
from itertools import product as every
from typing import Any

import httpx
import pytest
import test_plan_grid
from test_forecast_runs import HORIZON, manifest
from test_grid_ranges import errors_table
from test_plan_adjustments import Plan
from test_plan_grid import FIRST, KEYS, LEVELS, TYPES, WEEKS, Grid, at, build, node, series, tree

from horizon.core.clickhouse import ClickHouse
from horizon.core.permissions import PLANNING_ADMIN
from horizon.modules.planning.domain import edits as rules

pytestmark = [pytest.mark.integration, pytest.mark.slow]

MEMBERS = {"product": "item", "location": "location", "customer": "customer", "channel": "channel"}
type Sums = dict[tuple[str | None, ...], float]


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


def named(hierarchy: str, level: int) -> str:
    """The dimension of a level."""
    return MEMBERS[hierarchy] if level == 1 else f"{hierarchy}_level_{level}"


async def metrics(g: Grid, *names: str, version: str | None = None, **body: Any) -> httpx.Response:  # noqa: ANN401
    options = {"tenant": body.pop("tenant")} if "tenant" in body else {}
    of = {} if version is None else {"plan_version_id": version}
    sent = {"version": 1, "metrics": list(names), "limit": 1000, **of, **body}
    return await g.ask("POST", "/metrics:query", json=sent, **options)


def sums(answer: httpx.Response, metric: str = "plan_quantity") -> Sums:
    assert answer.status_code == 200, answer.text
    assert not answer.json()["truncated"]
    return {tuple(row["dimensions"].values()): row["values"][metric] for row in answer.json()["rows"]}


def refused(answer: httpx.Response, status: int, code: str) -> str:
    assert (answer.status_code, answer.json()["code"]) == (status, code), answer.text
    detail: str = answer.json()["detail"]
    return detail


def equal(found: Sums, wanted: Sums) -> bool:
    """To the last digits of a float: ClickHouse adds in any order, so two reads of the same rows may differ there."""
    return found == pytest.approx(wanted, rel=1e-12, abs=1.1e-6)


async def of_grid(g: Grid, version: str, hierarchy: str, level: int, field: str, **body: Any) -> Sums:  # noqa: ANN401
    answer = await g.query([(hierarchy, level)], version, **body)
    assert answer.status_code == 200, answer.text
    found = answer.json()
    return {
        (row["code"], period): value
        for row in found["rows"]
        for period, value in zip(found["periods"], row[field], strict=True)
    }


async def same_as_the_grid(g: Grid, version: str) -> None:
    for hierarchy, level in every(KEYS, range(1, LEVELS + 1)):
        by = {"dimensions": [named(hierarchy, level), "period"]}
        for bucket in ({}, {"bucket": "month"}):
            answer = await metrics(g, "plan_quantity", "plan_forecast_quantity", version=version, **by, **bucket)
            for metric, field in (("plan_quantity", "consensus"), ("plan_forecast_quantity", "values")):
                wanted = await of_grid(g, version, hierarchy, level, field, **bucket)
                assert equal(sums(answer, metric), wanted), (hierarchy, level, metric, bucket)
    # A filter also cuts what the edits add, and their fold.
    for (hierarchy, level, code), by in every(
        (("product", 1, "I0"), ("location", 2, "LO2-0"), ("customer", 3, "CU3-0")), (("channel", 1), ("product", 2))
    ):
        inside = [{"hierarchy": hierarchy, "level": level, "codes": [code]}]
        wanted = await of_grid(g, version, *by, "consensus", filters=inside)
        filters = [{"dimension": named(hierarchy, level), "codes": [code]}]
        answer = await metrics(g, "plan_quantity", version=version, dimensions=[named(*by), "period"], filters=filters)
        assert wanted and equal(sums(answer), wanted), (hierarchy, level, by)
    whole = await of_grid(g, version, "product", 8, "consensus")
    assert equal(sums(await metrics(g, "plan_quantity", version=version)), {(): sum(whole.values())})


def test_plan_quantities_are_those_of_the_grid(grid: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rules, "FOLD_ROWS", len(series()))  # an edit of the whole plan is folded

    async def scenario(g: Grid) -> None:
        plan = await Plan.new(g)
        await same_as_the_grid(g, plan.id)  # no edits

        item = ("product", 1, ["I0"])
        await plan.edit("scale", 2, item)
        await plan.edit("scale", 1.37)
        assert await plan.folds() == [2]
        await plan.edit("delta", 70.123456, ("location", 2, ["LO2-0"]), first=WEEKS[1].isoformat())
        undone = await plan.edit("set_total", 5000, ("customer", 1, ["C1"]))
        await plan.undo(undone)
        await plan.edit("scale", 0.7, ("product", 1, ["I3"]))

        real = ClickHouse.insert

        async def twice(self: ClickHouse, who: Any, sql: str, body: Any, params: Any, settings: Any) -> None:  # noqa: ANN401
            await real(self, who, sql, body, params, settings)
            await real(self, who, sql, body, params, settings | {"insert_deduplication_token": str(uuid.uuid4())})

        assert (await plan.post("scale", 3, item)).status_code == 202
        with monkeypatch.context() as patched:
            patched.setattr(ClickHouse, "insert", twice)
            await plan.apply()
        (failed,) = (await plan.ask("GET", "/adjustments", params={"limit": 1})).json()["items"]
        assert failed["status"] == "failed"

        await same_as_the_grid(g, plan.id)
        answer = (await metrics(g, "plan_quantity", version=plan.id)).json()
        assert (answer["edits_seq"], answer["edits_pending"]) == (await plan.seq(), False)
        assert (answer["source"], answer["plan_version_id"]) == ("plan", plan.id)

        # Asked for and not applied yet: the answer says that there is more to come.
        assert (await plan.post("scale", 1.1)).status_code == 202
        waiting = (await metrics(g, "plan_quantity", version=plan.id)).json()
        assert waiting["edits_pending"] and waiting["rows"] == answer["rows"]

    grid(scenario)


def test_the_plan_and_its_forecast_come_side_by_side(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await Plan.new(g)
        await plan.edit("scale", 1.5, ("location", 1, ["L0"]))
        both = ("plan_quantity", "plan_forecast_quantity")
        answer = await metrics(g, *both, version=plan.id, dimensions=["location"], order_by="plan_quantity")
        found = {row["dimensions"]["location"]: row["values"] for row in answer.json()["rows"]}
        expected = {code: sum(values) for code, values in g.expected("location", 1).items()}
        for code, values in found.items():
            assert values["plan_forecast_quantity"] == pytest.approx(expected[code])
            assert values["plan_quantity"] == pytest.approx(expected[code] * (1.5 if code == "L0" else 1))
        shown = [values["plan_quantity"] for values in found.values()]
        assert shown == sorted(shown, reverse=True) and list(found)[0] == "L0"
        top = await metrics(g, *both, version=plan.id, dimensions=["location"], order_by="plan_quantity", limit=1)
        assert top.json()["truncated"] and top.json()["rows"] == answer.json()["rows"][:1]

        run_id = (await g.ask("GET", f"/plan-versions/{plan.id}")).json()["run_id"]
        assert (answer.json()["run_id"], answer.json()["snapshot_id"]) == (run_id, str(g.snapshot_id))
        window = {"first": WEEKS[1].isoformat(), "last": WEEKS[2].isoformat()}
        cut = sums(await metrics(g, "plan_forecast_quantity", version=plan.id, **window), "plan_forecast_quantity")
        assert cut == {(): pytest.approx(sum(sum(values[1:3]) for values in g.expected("product", 8).values()))}
        after = {"first": (WEEKS[-1] + timedelta(days=1)).isoformat()}
        for nothing in (after, {"filters": [{"dimension": "item", "codes": ["NONE"]}]}):
            assert sums(await metrics(g, "plan_quantity", version=plan.id, **nothing)) == {}

    grid(scenario)


def test_the_plan_published_last_answers_also_when_frozen(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        refused(await metrics(g, "plan_quantity"), 404, "plan_version_not_found")  # none is published

        async def move(plan: Plan, *moves: str) -> None:
            for step in moves:
                path = f"/v1/plan-versions/{plan.id}:{step}"
                headers = g.api.caller(g.acme, ("demand-planner", "approver")) | {"If-Match": "*"}
                moved = await g.api.http.post(path, headers=headers)
                assert moved.status_code == 200, moved.text

        async def answers() -> str:
            found: str = (await metrics(g, "plan_quantity")).json()["plan_version_id"]
            return found

        first, second, draft = [await Plan.new(g) for _ in range(3)]
        await move(first, "submit", "publish")
        assert await answers() == first.id
        await move(first, "freeze")
        assert await answers() == first.id
        await move(draft, "submit")
        await move(second, "submit", "publish")
        assert await answers() == second.id
        named_one = await metrics(g, "plan_quantity", version=draft.id)  # any state, when it is named
        assert named_one.json()["plan_version_id"] == draft.id

    grid(scenario)


async def last_read(g: Grid) -> int:
    """The rows that ClickHouse read for the newest metric query."""
    s = g.serving
    await s.clickhouse.execute(s.admin, "SYSTEM FLUSH LOGS query_log")
    (last,) = await s.clickhouse.query(
        s.admin,
        "SELECT read_rows FROM system.query_log WHERE type = 'QueryFinish' AND current_database = {db:String} "
        "AND query LIKE '%SETTINGS max_rows_to_read%' AND query NOT LIKE '%query_log%' "
        "ORDER BY event_time_microseconds DESC LIMIT 1",
        {"db": s.clickhouse.database},
    )
    return int(str(last["read_rows"]))


def test_a_planned_run_gives_the_same_forecast_as_before(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        run_id = await g.run(errors_table())  # with its rows by period
        ask = partial(metrics, g, "forecast_quantity", run_id=str(run_id))
        shapes: list[dict[str, Any]] = [
            {},
            {"dimensions": ["item"]},
            {"dimensions": ["item"], "order_by": "forecast_quantity"},
            {"dimensions": ["period", "item"], "bucket": "month"},
            {"dimensions": ["period"], "filters": [{"dimension": "item", "codes": ["I1", "I2"]}]},
            {"first": WEEKS[1].isoformat(), "last": WEEKS[3].isoformat()},
            {"filters": [{"dimension": "item", "codes": ["NONE"]}]},
        ]
        before = [(await ask(**shape)).json() for shape in shapes]
        by_period = await last_read(g)
        await g.load(await g.plan(run_id))
        after = [(await ask(**shape)).json() for shape in shapes]
        assert await last_read(g) < by_period

        for one, other in zip(before, after, strict=True):
            assert [row["dimensions"] for row in one["rows"]] == [row["dimensions"] for row in other["rows"]]
            values = [[row["values"]["forecast_quantity"] for row in answer["rows"]] for answer in (one, other)]
            assert values[1] == pytest.approx(values[0])
            assert one | {"rows": 0} == other | {"rows": 0}
        refused(await ask(dimensions=["period"], bucket="day"), 422, "invalid_metric_query")

    grid(scenario)


def test_levels_group_and_filter_across_hierarchies(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        wanted: Sums = defaultdict(float)
        for row in filter(at("customer", 2, "CU2-0"), filter(at("channel", 1, "H1"), g.rows)):
            nodes = (("product", 3), ("location", 2), ("product", 2), ("channel", 1))
            wanted[tuple(node(name, row[KEYS[name]], level) for name, level in nodes)] += row["forecast"]
        answer = await metrics(
            g,
            "plan_quantity",
            version=g.version,
            dimensions=["product_level_3", "location_level_2", "product_level_2", "channel"],
            filters=[
                {"dimension": "customer_level_2", "codes": ["CU2-0"]},
                {"dimension": "channel", "codes": ["H1", "NONE"]},
            ],
        )
        assert sums(answer) == pytest.approx(dict(wanted)) and len(wanted) > 8
        inside = await metrics(
            g,
            "plan_quantity",
            version=g.version,
            dimensions=["item"],
            filters=[{"dimension": "product_level_2", "codes": ["PR2-0", "PR2-2"]}],
        )
        expected = g.expected("product", 1, at("product", 2, "PR2-0", "PR2-2"))
        assert sums(inside) == pytest.approx({(code,): sum(values) for code, values in expected.items()})

    grid(scenario)


def test_a_plan_keeps_the_tree_it_was_made_with(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        by = {"dimensions": ["location_level_2"]}
        before = (await metrics(g, "plan_quantity", version=g.version, **by)).json()

        async def moved(base: int, node_code: Callable[[str], str | None]) -> None:
            body = tree("location") | {"base_version": base}
            body["leaves"] = [
                {"member_code": leaf["member_code"], "node_code": node_code(leaf["member_code"])}
                for leaf in body["leaves"]
            ]
            made = await g.ask("POST", "/hierarchies/location/versions", PLANNING_ADMIN, json=body)
            assert made.status_code == 201, made.text

        await moved(1, lambda _: "LO2-1")
        newer = await g.plan(await g.run())  # of a run of its own: another test may have published one since
        await g.load(newer)
        await moved(2, lambda member: node("location", member, 2))  # for the plans of the other tests

        assert (await metrics(g, "plan_quantity", version=g.version, **by)).json() == before
        assert set(sums(await metrics(g, "plan_quantity", version=newer, **by))) == {("LO2-1",)}

    grid(scenario)


def test_series_under_no_node_have_a_row(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        total = sums(await metrics(g, "plan_quantity", version=g.version))[()]
        found = sums(await metrics(g, "plan_quantity", version=g.version, dimensions=["product_level_8"]))
        expected = {(code,): sum(values) for code, values in g.expected("product", 8).items()}
        assert found == pytest.approx(expected) and set(found) == {("PR8-0",), (None,)}
        assert sum(found.values()) == pytest.approx(total)
        assert list(found)[-1] == (None,)  # last, as in the grid

    grid(scenario)


def test_demand_types_are_never_added(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        version = await g.plan(await g.run(demand_types=TYPES))
        await g.load(version)
        unnamed = await metrics(g, "plan_quantity", version=version, dimensions=["item"])
        assert "never add up" in refused(unnamed, 422, "invalid_metric_query")
        each = sums(await metrics(g, "plan_quantity", version=version, dimensions=["demand_type"]))
        assert set(each) == {(one,) for one in TYPES}
        for one in TYPES:
            only = {"filters": [{"dimension": "demand_type", "codes": [one]}]}
            assert sums(await metrics(g, "plan_quantity", version=version, **only)) == {(): pytest.approx(each[one,])}
            of_type = await metrics(g, "plan_quantity", version=version, dimensions=["item", "period"], **only)
            assert equal(sums(of_type), await of_grid(g, version, "product", 1, "consensus", demand_type=one))
        without = await metrics(g, "plan_quantity", version=g.version, dimensions=["demand_type"])
        refused(without, 422, "invalid_metric_query")

    grid(scenario)


@pytest.mark.parametrize("periods", [4, 52])
def test_a_question_reads_one_row_per_series(grid: Run, monkeypatch: pytest.MonkeyPatch, periods: int) -> None:
    """How long 2 million series take is not judged in CI. What it follows from is: a question reads the series, not
    series × periods, and the members of the hierarchies it names. ClickHouse counts whole granules, before the
    conditions, and merges the parts of other runs when it likes, so the bound is what the tables hold."""
    monkeypatch.setattr(test_plan_grid, "WEEKS", [FIRST + timedelta(weeks=n) for n in range(periods)])
    monkeypatch.setattr(test_plan_grid, "manifest", lambda *of, **more: replace(manifest(*of, **more), horizon=periods))

    async def scenario(g: Grid) -> None:
        kept = g.rows
        try:
            run_id = await g.run(errors_table())
        finally:
            g.rows = kept
        version = await g.plan(run_id)
        await g.load(version)
        count = f"SELECT count() AS n FROM forecast_series_by_code WHERE run_id = '{run_id}'"  # noqa: S608
        most = await g.serving.count(g.acme.tenant_id, count)
        assert len(series()) <= most < len(series()) * 1.5  # a few cut by the end of a part
        held = await g.serving.count(g.acme.tenant_id, "SELECT count() AS n FROM forecast_series_by_code")
        members = await g.serving.count(g.acme.tenant_id, "SELECT count() AS n FROM hierarchy_members")
        if periods == 52:
            assert held + 2 * members < len(series()) * periods  # so reading every period would be seen
        shapes: list[dict[str, Any]] = [
            {},
            {"dimensions": ["period"], "bucket": "month"},
            {"dimensions": ["location_level_3"]},
            {"dimensions": ["product_level_2", "customer_level_4", "period"], "order_by": "plan_quantity"},
            {"dimensions": ["item"], "filters": [{"dimension": "location_level_2", "codes": ["LO2-0"]}]},
        ]
        for shape in shapes:
            assert (await metrics(g, "plan_quantity", version=version, **shape)).status_code == 200
            assert await last_read(g) <= held + 2 * members + 1, shape
        by_run = await metrics(g, "forecast_quantity", run_id=str(run_id))
        assert by_run.status_code == 200 and await last_read(g) <= held + 1

    grid(scenario)


def test_a_plan_that_is_not_loaded_has_its_load_started(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        version = await g.plan(await g.run())
        waiting = await metrics(g, "plan_quantity", version=version)
        refused(waiting, 409, "grid_not_ready")
        assert int(waiting.headers["retry-after"]) >= 1
        async with g.worker(), asyncio.timeout(60):
            while (answer := await metrics(g, "plan_quantity", version=version)).status_code == 409:
                await asyncio.sleep(1)
        assert sums(answer) == {(): pytest.approx(sum(sum(one) for one in g.expected("product", 8).values()))}

    grid(scenario)


def test_another_tenants_plan_is_not_found(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        assert (await metrics(g, "plan_quantity", version=g.version)).status_code == 200
        for theirs in ({"version": g.version}, {}):  # named, or the one published last: globex has none
            refused(await metrics(g, "plan_quantity", tenant=g.other, **theirs), 404, "plan_version_not_found")

    grid(scenario)


def test_what_a_plan_does_not_have_is_refused(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        run_id = (await g.ask("GET", f"/plan-versions/{g.version}")).json()["run_id"]
        for metric, body in (
            ("plan_quantity", {"plan_version_id": g.version, "run_id": run_id}),
            ("forecast_quantity", {"plan_version_id": g.version}),
            ("plan_quantity", {"plan_version_id": g.version, "dimensions": ["period"], "bucket": "day"}),
            ("plan_quantity", {"plan_version_id": g.version, "dimensions": ["product_level_9"]}),
        ):
            refused(await metrics(g, metric, **body), 422, "invalid_metric_query")
        assert HORIZON == len(WEEKS)

    grid(scenario)
