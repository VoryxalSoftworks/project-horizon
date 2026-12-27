"""How an edit is shared between series (issue #107, 05-planning-engine §5.1), through the API, in PostgreSQL and in
ClickHouse, on the plans of `test_plan_adjustments.py`, with a data snapshot whose every sale is known. What the edits
have to do is worked out here in Python, cell by cell. Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import random
import uuid
from collections.abc import Iterator, Sequence
from contextlib import AsyncExitStack
from dataclasses import replace
from functools import partial
from typing import Any

import pytest
from test_demand_snapshots import committed
from test_forecast_runs import HORIZON
from test_plan_adjustments import Plan, Run, cut, refused, same
from test_plan_copies import copied, log, numbers, publish, report, rows
from test_plan_grid import KEYS, WEEKS, Grid, build, series

from horizon.core.canonical.contracts import Grain
from horizon.core.clickhouse import ClickHouse, ClickHouseError
from horizon.modules.forecasting import api as forecasting
from horizon.modules.ingestion import api as ingestion
from horizon.modules.planning.application.apply_edits import apply_edits
from horizon.modules.planning.domain import edits as rules
from horizon.modules.planning.domain.errors import GridNotReady
from horizon.modules.planning.infrastructure import edit_reads

pytestmark = [pytest.mark.integration, pytest.mark.slow]

I0, I1, I2 = (("product", 1, [code]) for code in ("I0", "I1", "I2"))
BRAND = ("product", 2, ["PR2-0"])  # of the items I0 and I1
PAST = 20  # weeks of sales before the plan
Weights = list[float]


def sales(place: int, ago: int) -> float | None:
    """What the series sold so many weeks before the plan: nothing at all, for one in four."""
    return None if place % 4 == 3 else float((place * 7 + ago * 3) % 11 + place % 3)


def sold(weeks: int = PAST) -> Weights:
    return [sum(sales(place, ago) or 0 for ago in range(1, weeks + 1)) for place in range(len(series()))]


def upload() -> tuple[bytes, ingestion.ColumnMapping]:
    lines = [",".join([*KEYS.values(), "week", "qty"])]
    first = WEEKS[0]
    for place, keys in enumerate(series()):
        for ago in range(PAST, 0, -1):
            quantity = sales(place, ago)
            if quantity is not None:
                day = first - (WEEKS[1] - first) * ago
                lines.append(",".join([*(keys[name] for name in KEYS), day.isoformat(), str(quantity)]))
    mapping = ingestion.ColumnMapping(
        dataset="demand_history",
        columns={**{code: code for code in KEYS.values()}, "period_start": "week", "quantity": "qty"},
        constants={"observation_state": "observed"},
        grain=Grain(frozenset(KEYS.values()), "week"),
    )
    return ("\n".join(lines) + "\n").encode(), mapping


@pytest.fixture(scope="module")
def grid(file_stack: Any) -> Iterator[Run]:  # noqa: ANN401
    """The stack of `test_plan_adjustments.py`, whose tenant also has these sales. They are committed here: what loads
    settings inside a test would reach the local defaults, and not this file's databases."""
    with asyncio.Runner() as runner:
        opened = AsyncExitStack[Any]()
        try:
            made = runner.run(build(file_stack, opened))
            made.api.app.state.rate_limiter = None  # one caller makes every request of this file
            made.snapshot_id = runner.run(committed(made.acme, *upload())).id
            yield lambda scenario: runner.run(scenario(made))  # type: ignore[arg-type]
        finally:
            runner.run(opened.aclose())


async def planned(g: Grid, zero: Sequence[str] = ()) -> Plan:
    """A draft on a run with these sales. The forecast of the items in `zero` is zero."""
    found, base = rows(), numbers()
    for row in found:
        if row["item_code"] in zero:
            row |= dict.fromkeys(("forecast", "p10", "p50", "p90"), 0.0)
    for place, keys in enumerate(series()):
        if keys["product"] in zero:
            base[place] = [0.0] * HORIZON
    plan = Plan(g, await g.plan(await publish(g, found)), base)
    await g.load(plan.id)
    return plan


def share(
    plan: Plan,
    forecast: list[list[float]],
    weights: Weights,
    rule: str,
    operation: str,
    value: float,
    *scope: Any,  # noqa: ANN401
    **periods: str | None,
) -> str:
    """Do to `plan.numbers` what the edit has to do, and say what it is shared by."""
    cells = plan.cells(*scope, **periods)
    places, weeks = sorted({row for row, _ in cells}), sorted({week for _, week in cells})
    now = [sum(plan.numbers[row][week] for row in places) for week in weeks]
    then = [sum(forecast[row][week] for row in places) for week in weeks]
    total = sum(now)
    after = {"set_total": value, "delta": total + value, "scale": total * value}[operation]
    if rule == "proportional" and (total > 1e-6 or sum(then) > 1e-6):
        source = plan.numbers if total > 1e-6 else forecast
        by = total if total > 1e-6 else sum(then)
        for row, week in cells:
            plan.numbers[row][week] = source[row][week] * after / by
        return "consensus" if total > 1e-6 else "statistical"
    history = rule == "reference" or (rule == "proportional" and any(weights[row] for row in places))
    weight = {row: weights[row] if history else 1.0 for row in places}
    shape = now if total > 1e-6 else then if sum(then) > 1e-6 else [1.0] * len(weeks)
    for week, part in zip(weeks, shape, strict=True):
        for row in places:
            kept = 0 if operation == "set_total" else plan.numbers[row][week]
            plan.numbers[row][week] = kept + value * part / sum(shape) * weight[row] / sum(weight.values())
    return "history" if history else "equal"


async def edit(plan: Plan, operation: str, value: float, *scope: Any, **body: Any) -> dict[str, Any]:  # noqa: ANN401
    made = await plan.post(operation, value, *scope, **body)
    assert made.status_code == 202, made.text
    await plan.apply()
    (found,) = (await plan.ask("GET", "/adjustments", params={"limit": 1})).json()["items"]
    return found  # type: ignore[no-any-return]


async def written(plan: Plan) -> dict[tuple[str, int], tuple[int, str]]:
    """The bytes of every row of the edits and folds, as a hash of each."""
    s, found = plan.grid.serving, {}
    for table in ("plan_edits", "plan_folds"):
        sql = (
            "SELECT seq, count() AS n, toString(groupBitXor(cityHash64(series_id, item_code, location_code, "  # noqa: S608
            "customer_code, channel_code, arrayMap(value -> reinterpretAsUInt64(value), added)))) AS h "
            f"FROM {table}_all WHERE plan_version_id = {{version:UUID}} GROUP BY seq"
        )
        for row in await s.clickhouse.query(s.admin, sql, {"version": uuid.UUID(plan.id)}):
            found[table, int(str(row["seq"]))] = int(str(row["n"])), str(row["h"])
    return found


def test_each_rule_hits_its_total_at_every_level(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        for rule, looked in (("proportional", None), ("equal", None), ("reference", 13), ("reference", None)):
            plan, weights = await planned(g, zero=["I1"]), sold(looked or PAST)
            for operation, value, scope, weeks in (
                ("set_total", 5000.0, (BRAND,), {"first": WEEKS[1].isoformat(), "last": WEEKS[3].isoformat()}),
                ("delta", 777.7, (BRAND, ("location", 1, ["L1"])), {}),
                ("set_total", 1234.5, (("location", 1, ["L0"]),), {"last": WEEKS[2].isoformat()}),
            ):
                before = [list(row) for row in plan.numbers]
                body = {"rule": rule, **weeks} | ({} if looked is None else {"reference_periods": looked})
                preview = (await plan.preview(operation, value, *scope, **body)).json()
                basis = share(plan, numbers(), weights, rule, operation, value, *scope, **weeks)
                made = await edit(plan, operation, value, *scope, **body)
                assert (made["status"], made["rule"], made["basis"]) == ("applied", rule, basis), made
                assert made["reference_periods"] == (None if rule != "reference" else looked or 52)
                places = {row for row, _ in plan.cells(*scope, **weeks)}
                inside = sorted({week for _, week in plan.cells(*scope, **weeks)})
                had, has = (
                    {row for row in places if sum(of[row][week] for week in inside) > 1e-6}
                    for of in (before, plan.numbers)
                )
                assert preview["series"] == len(places) and preview["basis"] == basis
                assert preview["bucket"] == "week"
                assert preview["series_from_zero"] == len(has - had)
                assert preview["series_to_zero"] == len(had - has)
                assert preview["series_at_zero"] == len(places - had - has)
                assert preview["series_changed"] == made["series"]
                assert preview["after"] - preview["before"] == pytest.approx(made["delta"])
                await plan.check()

    grid(scenario)


def test_a_reference_is_what_was_sold_in_its_window(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        s = g.serving
        run = uuid.UUID((await plan.ask("GET", "")).json()["run_id"])
        sql = "SELECT item_code, location_code, customer_code, channel_code, sold FROM history_series_by_code "
        found = await s.clickhouse.query(s.admin, sql + "WHERE run_id = {run:UUID}", {"run": run})
        held = {tuple(row[code] for code in KEYS.values()): row["sold"] for row in found}
        for place, keys in enumerate(series()):
            past = [sales(place, ago) or 0.0 for ago in range(PAST, 0, -1)]
            wanted = None if place % 4 == 3 else [0.0] * (52 - PAST) + past
            assert held.get(tuple(keys[name] for name in KEYS)) == wanted, keys
        for looked in (1, 4):
            preview = await plan.preview("set_total", 900, I2, rule="reference", reference_periods=looked)
            weights = [sold(looked)[row] for row in sorted({row for row, _ in plan.cells(I2)})]
            assert preview.json()["series_to_zero"] == sum(not one for one in weights), preview.text

    grid(scenario)


def test_an_edit_by_each_rule_is_undone(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g, zero=["I1"])
        before = await plan.everything()
        for body in ({"rule": "equal"}, {"rule": "reference", "reference_periods": 5}, {"rule": "proportional"}):
            made = await edit(plan, "set_total", 4321.1, BRAND, **body)
            assert not same(await plan.everything(), before)
            assert (await plan.ask_undo(made)).status_code == 202
            await plan.apply()
            undo = (await log(plan))[-1]
            assert (undo["status"], undo["rule"], undo["basis"]) == ("applied", None, None)
            assert same(await plan.everything(), before)

    grid(scenario)


def test_a_scope_at_zero_falls_back_in_order(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan, weights = await planned(g, zero=["I1", "I2"]), sold()
        # The plan is at zero and the forecast is not.
        await edit(plan, "set_total", 0, I0)
        never = next(keys for place, keys in enumerate(series()) if keys["product"] == "I2" and sales(place, 1) is None)
        alone = [(name, 1, [code]) for name, code in never.items()]
        for scope, basis in (([I0], "statistical"), ([I1], "history"), (alone, "equal")):
            for row, week in plan.cells(I0) if scope == [I0] else []:
                plan.numbers[row][week] = 0
            refused(await plan.preview("scale", 2, *scope), 422, "nothing_to_spread")
            preview = (await plan.preview("set_total", 600.6, *scope)).json()
            assert preview["basis"] == basis, preview
            assert share(plan, numbers_of(["I1", "I2"]), weights, "proportional", "set_total", 600.6, *scope) == (basis)
            made = await edit(plan, "set_total", 600.6, *scope)
            assert (made["status"], made["basis"], made["series"]) == ("applied", basis, preview["series_changed"])
            await plan.check()

    grid(scenario)


def numbers_of(zero: Sequence[str]) -> list[list[float]]:
    """The forecast of a plan of `planned`."""
    found = numbers()
    return [[0.0] * HORIZON if keys["product"] in zero else row for keys, row in zip(series(), found, strict=True)]


def test_a_rule_that_does_not_fit_is_refused(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        for operation, value, body, code in (
            ("scale", 2, {"rule": "equal"}, "invalid_adjustment"),
            ("scale", 2, {"rule": "reference"}, "invalid_adjustment"),
            ("delta", -1, {"rule": "equal"}, "invalid_adjustment"),
            ("delta", -1, {"rule": "reference"}, "invalid_adjustment"),
            ("set_total", 5, {"rule": "equal", "reference_periods": 4}, "invalid_adjustment"),
            ("set_total", 5, {"rule": "reference", "reference_periods": 53}, "invalid_adjustment"),
            ("set_total", 5, {"rule": "reference", "reference_periods": 0}, "validation_failed"),
            ("set_total", 5, {"rule": "thirds"}, "validation_failed"),
        ):
            for ask in (plan.preview, plan.post):
                refused(await ask(operation, value, I0, **body), 422, code)
        # Nothing was sold, and equal shares were not asked for.
        never = next(keys for place, keys in enumerate(series()) if sales(place, 1) is None)
        scope = [(name, 1, [code]) for name, code in never.items()]
        refused(await plan.preview("set_total", 5, *scope, rule="reference"), 422, "nothing_to_spread")
        refused(await plan.preview("set_total", 5, ("product", 1, ["NO"]), rule="equal"), 422, "nothing_to_spread")
        assert await log(plan) == []

    grid(scenario)


@pytest.mark.parametrize("most", [20, 10**6])
def test_random_edits_keep_their_totals(grid: Run, monkeypatch: pytest.MonkeyPatch, most: int) -> None:
    cut(monkeypatch, most)
    monkeypatch.setattr(rules, "FOLD_ROWS", 40)
    chance = random.Random(107 + most)  # noqa: S311 - a repeatable test
    scopes: list[tuple[Any, ...]] = [(), (BRAND,), (I1,), (I2, ("location", 1, ["L0"])), (("channel", 1, ["H1"]),)]

    async def scenario(g: Grid) -> None:
        refusals = 0
        for _ in range(4):
            plan, forecast = await planned(g, zero=["I1"]), numbers_of(["I1"])
            for _ in range(7):
                rule = chance.choice(["proportional", "equal", "reference"])
                operation = chance.choice(
                    ["set_total", "delta", "scale"] if rule == "proportional" else ["set_total", "delta"]
                )
                value = chance.choice([0, 0.001, 17.3, 5000.25, 1e7]) if operation != "scale" else chance.uniform(0, 3)
                scope, looked = chance.choice(scopes), chance.randint(1, 52)
                weeks = {"first": WEEKS[chance.randrange(HORIZON)].isoformat()}
                weights = sold(min(looked, PAST)) if rule == "reference" else sold()
                body = {"rule": rule, **weeks} | ({"reference_periods": looked} if rule == "reference" else {})
                before = [list(row) for row in plan.numbers]
                answer = await plan.post(operation, value, *scope, **body)
                cells = plan.cells(*scope, **weeks)
                if answer.status_code == 422:
                    assert answer.json()["code"] == "nothing_to_spread", answer.text
                    nothing = sum(before[row][week] for row, week in cells) < 1e-6
                    assert nothing or (rule == "reference" and not any(weights[row] for row, _ in cells))
                    refusals += 1
                    continue
                await plan.apply()
                made = (await log(plan))[-1]
                basis = share(plan, forecast, weights, rule, operation, value, *scope, **weeks)
                assert (made["status"], made["basis"]) == ("applied", basis), made
                if operation == "set_total" and value:
                    left = (await plan.preview("scale", 1, *scope, **weeks)).json()
                    assert left["before"] == pytest.approx(value, abs=0.01)
                await plan.check()
        assert refusals < 14

    grid(scenario)


def test_a_total_that_is_off_fails_the_edit(grid: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        before, real = await plan.everything(), edit_reads.sum_added

        async def off(*asked: Any) -> float:  # noqa: ANN401
            return await real(*asked) + 0.02

        with monkeypatch.context() as patched:
            patched.setattr(edit_reads, "sum_added", off)
            made = await edit(plan, "set_total", 100, I0, rule="equal")
        assert (made["status"], made["error_code"], made["basis"]) == ("failed", "not_applied", None)
        assert same(await plan.everything(), before)
        made = await edit(plan, "set_total", 100, I0, rule="equal")
        share(plan, numbers(), sold(), "equal", "set_total", 100, I0)
        assert made["status"] == "applied"
        await plan.check()

    grid(scenario)


@pytest.mark.parametrize("folded", [False, True])
def test_a_replay_gives_the_same_bytes(grid: Run, monkeypatch: pytest.MonkeyPatch, folded: bool) -> None:
    cut(monkeypatch, 20)
    monkeypatch.setattr(rules, "FOLD_ROWS", 1 if folded else 10**9)

    async def scenario(g: Grid) -> None:
        plan = await planned(g, zero=["I1"])
        for turn in range(3):
            some = 1 + turn / 7
            for operation, value, scope, body in (
                ("scale", 1.1 * some, (), {}),
                ("set_total", 7001.3 * some, (BRAND,), {"rule": "equal", "first": WEEKS[turn].isoformat()}),
                ("delta", 333.3 * some, (("location", 1, ["L1"]),), {"rule": "reference", "reference_periods": 7}),
                ("set_total", 9000.7 * some, (I2,), {"rule": "reference"}),
                ("delta", -11.1 * some, (I0,), {}),
            ):
                made = await edit(plan, operation, value, *scope, **body)
                assert made["status"] == "applied", made
        assert (await plan.ask_undo(made)).status_code == 202
        await plan.apply()
        before = await written(plan)
        assert bool(await plan.folds()) == folded and len(before) == 16 + len(await plan.folds())

        s, real = g.serving, ClickHouse.parquet
        run = uuid.UUID((await plan.ask("GET", "")).json()["run_id"])
        for some, limits in (("seq % 3 = 0", "max_threads = 1"), ("1", "max_block_size = 7, max_threads = 3")):

            async def otherwise(self: ClickHouse, who: Any, sql: str, params: Any = None, by: str = limits) -> bytes:  # noqa: ANN401
                return await real(self, who, f"{sql} SETTINGS {by}", params)

            await plan.lose("plan_edits", some)
            await plan.lose("plan_folds")
            await s.clickhouse.execute(
                s.admin, "DELETE FROM history_series_by_code WHERE run_id = {run:UUID}", {"run": run}
            )
            assert await written(plan) != before
            with monkeypatch.context() as patched:
                patched.setattr(ClickHouse, "parquet", otherwise)
                await forecasting.load_grid_history(
                    *(g.work, g.storage, s.clickhouse, s.identities, g.acme, run, "forecast_series_by_code"),
                    *(WEEKS[0] - (WEEKS[1] - WEEKS[0]) * 52, WEEKS[0], 52),
                    again=f":{limits}",
                )
                await plan.replay()
            assert await written(plan) == before

    grid(scenario)


def test_another_attempt_takes_the_shares_of_the_first(grid: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    """The last bits of a sum may be others the second time, and some slices already have their rows."""
    cut(monkeypatch, 3)

    async def scenario(g: Grid) -> None:
        real, scope = ClickHouse.insert, edit_reads.read_scope
        for body in ({}, {"rule": "equal"}, {"rule": "reference"}):
            plan, sent = await planned(g), 0
            assert (await plan.post("set_total", 7001.3, BRAND, **body)).status_code == 202

            async def once(self: ClickHouse, *args: Any, **options: Any) -> None:  # noqa: ANN401
                nonlocal sent
                sent += 1
                if sent == 2:
                    raise ClickHouseError(202, "TOO_MANY_SIMULTANEOUS_QUERIES")
                await real(self, *args, **options)

            async def nearly(*asked: Any) -> Any:  # noqa: ANN401
                totals, shape = await scope(*asked)
                return [replace(one, current=one.current * (1 + 1e-15)) for one in totals], [
                    one * (1 + place * 1e-15) for place, one in enumerate(shape)
                ]

            with monkeypatch.context() as patched:
                patched.setattr(ClickHouse, "insert", once)
                with pytest.raises(ClickHouseError):
                    await plan.apply()
            with monkeypatch.context() as patched:
                patched.setattr(edit_reads, "read_scope", nearly)
                await plan.apply()
            assert (await log(plan))[-1]["status"] == "applied"
            before = await written(plan)
            await plan.lose("plan_edits")
            await plan.replay()
            assert await written(plan) == before

    grid(scenario)


async def without_a_rule(plan: Plan, operation: str, value: float, *scope: Any) -> dict[str, Any]:  # noqa: ANN401
    """An edit as the log has those from before there were rules."""
    made = await plan.post(operation, value, *scope)
    assert made.status_code == 202, made.text
    admin, id_ = plan.grid.admin, uuid.UUID(made.json()["id"])
    async with admin.transaction():
        await admin.execute("ALTER TABLE planning.adjustments DISABLE TRIGGER adjustments_end")
        await admin.execute("UPDATE planning.adjustments SET rule = NULL WHERE id = $1", id_)
        await admin.execute("ALTER TABLE planning.adjustments ENABLE TRIGGER adjustments_end")
    await plan.apply()
    return (await log(plan))[-1]


def test_an_edit_without_a_rule_is_applied_as_before(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g, zero=["I1"])
        for operation, value, scope in (("scale", 1.7, ()), ("set_total", 3000, (BRAND,)), ("delta", -50.5, (I2,))):
            made = await without_a_rule(plan, operation, value, *scope)
            assert (made["status"], made["rule"], made["basis"]) == ("applied", "proportional", None), made
            plan.expect(operation, value, *scope)
            await plan.check()
        # What had nothing to go by then has nothing now, here and in a copy.
        made = await without_a_rule(plan, "set_total", 10, I1)
        assert (made["status"], made["error_code"]) == ("failed", "nothing_to_spread")
        before = await plan.everything()
        await plan.lose("plan_edits")
        await plan.replay()
        assert same(await plan.everything(), before)
        copy = await copied(plan)
        assert same(await copy.everything(), before)
        assert [one["basis"] for one in await log(copy)] == [None] * 3

    grid(scenario)


def test_a_rule_is_worked_out_again_on_a_newer_run(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g, zero=["I1"])
        await edit(plan, "set_total", 5000, BRAND, rule="reference", reference_periods=4)
        await edit(plan, "delta", 600, ("location", 1, ["L1"]), rule="equal")
        await edit(plan, "set_total", 70, I1, ("location", 1, ["L0"]), first=WEEKS[2].isoformat())
        assert [one["basis"] for one in await log(plan)] == ["history", "equal", "consensus"]
        newer = await publish(g, rows(2))
        copy = await copied(plan, newer, numbers(2))
        first = [one for one in await log(copy) if one["basis"] == "history"]
        assert [(one["rule"], one["reference_periods"]) for one in first] == [("reference", 4)]
        weights = sold(4)
        share(copy, numbers(2), weights, "reference", "set_total", 5000, BRAND)
        share(copy, numbers(2), weights, "equal", "delta", 600, ("location", 1, ["L1"]))
        late = {"first": WEEKS[2].isoformat()}
        share(copy, numbers(2), sold(), "proportional", "set_total", 70, I1, ("location", 1, ["L0"]), **late)
        await copy.check()

        # An edit that falls back to something else there is in the report, whatever it adds.
        plan = await planned(g, zero=["I1"])
        made = await edit(plan, "set_total", 800, I1)
        assert made["basis"] == "history"
        copy = await copied(plan, await publish(g, rows(2)), numbers(2))
        (listed,) = await report(copy, threshold=1000)
        assert (listed["basis"], listed["status"]) == ("consensus", "applied")

    grid(scenario)


def test_a_history_that_is_not_loaded_is_asked_for(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        run = uuid.UUID((await plan.ask("GET", "")).json()["run_id"])
        forget = partial(g.admin.execute, "UPDATE planning.grid_loads SET history = NULL WHERE target_id = $1", run)
        await forget()
        refused(await plan.preview("set_total", 100, I0, rule="reference"), 409, "grid_not_ready")
        assert (await plan.preview("set_total", 100, I0, rule="equal")).status_code == 200  # which has no need of it
        # One that waits when it is gone fails, and the next one does not.
        await g.load(plan.id)
        assert (await plan.post("set_total", 100, I0, rule="reference")).status_code == 202
        assert (await plan.post("set_total", 100, I2)).status_code == 202
        await forget()
        await plan.apply()
        first, second = await log(plan)
        assert (first["status"], first["error_code"], second["status"]) == ("failed", "not_applied", "applied")
        # While it may still come, an edit that needs it waits, and one before it does not.
        assert (await plan.post("set_total", 90, I2)).status_code == 202
        await g.load(plan.id)
        assert (await plan.post("set_total", 90, I0, rule="reference")).status_code == 202
        await forget()
        s = g.serving
        with pytest.raises(GridNotReady):
            await apply_edits(g.work, s.clickhouse, s.identities, g.acme, uuid.UUID(plan.id), 1000, history_later=True)
        assert [one["status"] for one in (await log(plan))[-2:]] == ["applied", "pending"]
        await g.load(plan.id)
        assert (await plan.preview("set_total", 100, I0, rule="reference")).status_code == 200

    grid(scenario)
