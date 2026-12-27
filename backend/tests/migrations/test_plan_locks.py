"""Locks (issue #506, 05-planning-engine §5.6), through the API, in PostgreSQL and in ClickHouse, on the plans of
`test_plan_rules.py`. What an edit has to do around them is worked out here in Python, cell by cell. Run `make up`
first, then `pytest -m integration`."""

from __future__ import annotations

import random
import uuid
from collections.abc import Sequence
from typing import Any

import asyncpg
import httpx
import pytest
from test_plan_adjustments import APPROVER, PLANNER, Plan, Run, cut, levels, refused, same
from test_plan_copies import copied, log, numbers, publish, report, rows
from test_plan_grid import HORIZON, MEMBERS, WEEKS, Grid, node, series
from test_plan_rules import BRAND, I0, I1, I2, PAST, edit, grid, numbers_of, planned, sold, written

from horizon.core.clickhouse import ClickHouse
from horizon.modules.planning.domain import edits as rules
from horizon.modules.planning.domain import locks as lock_rules
from horizon.modules.planning.infrastructure import grid_reads

__all__ = ["grid"]  # the fixture
pytestmark = [pytest.mark.integration, pytest.mark.slow]

L0, L1 = (("location", 1, [code]) for code in ("L0", "L1"))
Cells = set[tuple[int, int]]


async def ask(plan: Plan, path: str, body: dict[str, Any], *roles: str, key: str = "") -> httpx.Response:
    g = plan.grid
    headers = g.api.caller(g.acme, roles or (PLANNER,)) | ({"Idempotency-Key": key} if key else {})
    return await g.api.http.post(f"/v1/plan-versions/{plan.id}/{path}", headers=headers, json=body)


async def ask_lock(plan: Plan, *scope: Any, role: str = PLANNER, key: str = "", **body: Any) -> httpx.Response:  # noqa: ANN401
    """Without `base_seq`, the author has seen everything."""
    if "base_seq" not in body:
        newest = (await plan.ask("GET", "/adjustments", params={"limit": 1})).json()["items"]
        body["base_seq"] = newest[0]["seq"] if newest else 0
    return await ask(plan, "locks", {"scope": levels(*scope), "reason": "Agreed", **body}, role, key=key)


async def lock(plan: Plan, *scope: Any, **body: Any) -> dict[str, Any]:  # noqa: ANN401
    made = await ask_lock(plan, *scope, **body)
    assert made.status_code == 202, made.text
    await plan.apply()
    return made.json()  # type: ignore[no-any-return]


async def unlock(plan: Plan, made: dict[str, Any]) -> dict[str, Any]:
    answer = await ask(plan, f"locks/{made['id']}:unlock", {"reason": "Free again"})
    assert answer.status_code == 202, answer.text
    await plan.apply()
    return answer.json()  # type: ignore[no-any-return]


async def bits(plan: Plan) -> list[list[bytes]]:
    """Every number of the plan as ClickHouse adds it up in the order of the edits: the bytes of each cell."""
    s, found = plan.grid.serving, {}
    run = uuid.UUID((await plan.ask("GET", "")).json()["run_id"])
    sql = (
        "SELECT item_code, location_code, customer_code, channel_code, arrayMap(value -> hex(value), "
        "arrayReduce('sumForEach', arrayMap(one -> one.2, arraySort(one -> one.1, groupArray((place, amounts)))))) "
        "AS v FROM (SELECT item_code, location_code, customer_code, channel_code, 0 AS place, forecast AS amounts "
        "FROM forecast_series_by_code WHERE run_id = {run:UUID} UNION ALL "
        "SELECT item_code, location_code, customer_code, channel_code, seq AS place, added AS amounts "
        "FROM plan_edits_all WHERE plan_version_id = {version:UUID}) GROUP BY ALL"
    )
    for row in await s.clickhouse.query(s.admin, sql, {"run": run, "version": uuid.UUID(plan.id)}):
        found[row["item_code"], row["location_code"], row["customer_code"], row["channel_code"]] = row["v"]
    keys = ("product", "location", "customer", "channel")
    return [found[tuple(one[name] for name in keys)] for one in series()]  # type: ignore[misc]


def around(
    plan: Plan,
    locked: Cells,
    forecast: list[list[float]],
    weights: Sequence[float],
    rule: str,
    operation: str,
    value: float,
    *scope: Any,  # noqa: ANN401
    **periods: str | None,
) -> str:
    """Do to `plan.numbers` what the edit has to do, and say what it is shared by, or why it is refused."""
    inside = plan.cells(*scope, **periods)
    free = [cell for cell in inside if cell not in locked]
    held = sum(plan.numbers[row][week] for row, week in inside if (row, week) in locked)
    total = sum(plan.numbers[row][week] for row, week in inside)
    if not free:
        return "scope_locked"
    after = {"set_total": value, "delta": total + value, "scale": total * value}[operation] - held
    if abs(after) < 1e-5:
        after = 0
    now = total - held
    then = sum(forecast[row][week] for row, week in free)
    if after < 0:
        return "locks_exceed_total"
    if now <= 1e-6 and after == 0:
        return "nothing_to_spread"
    if rule == "proportional" and (now > 1e-6 or then > 1e-6):
        source, by = (plan.numbers, now) if now > 1e-6 else (forecast, then)
        for row, week in free:
            plan.numbers[row][week] = source[row][week] * after / by
        return "consensus" if now > 1e-6 else "statistical"
    if operation == "scale":
        return "nothing_to_spread"
    sellers = any(weights[row] for row, _ in free)
    if rule == "reference" and not sellers:
        return "nothing_to_spread"
    history = rule == "reference" or (rule == "proportional" and sellers)
    weight = {row: weights[row] if history else 1.0 for row, _ in free}
    source = plan.numbers if now > 1e-6 else forecast
    weeks = sorted({week for row, week in free if weight[row]})
    shape = {week: sum(source[row][week] for row, other in free if other == week) for week in weeks}
    if sum(shape.values()) <= 1e-6:
        shape = dict.fromkeys(weeks, 1.0)
    amount = after if operation == "set_total" else value
    takes = {week: sum(weight[row] for row, other in free if other == week) for week in weeks}
    for row, week in free:
        kept = 0 if operation == "set_total" else plan.numbers[row][week]
        gets = amount * shape[week] / sum(shape.values()) * weight[row] / takes[week] if week in shape else 0
        plan.numbers[row][week] = kept + gets
    return "history" if history else "equal"


@pytest.mark.parametrize("most", [20, 10**6])
def test_no_edit_changes_a_locked_cell(grid: Run, monkeypatch: pytest.MonkeyPatch, most: int) -> None:
    """Edits by every rule and at every level between locks that come and go, in one slice and in many."""
    cut(monkeypatch, most)
    monkeypatch.setattr(rules, "FOLD_ROWS", 10**9)  # `bits` adds the edits up itself
    chance = random.Random(506 + most)  # noqa: S311 - a repeatable test
    scopes: list[tuple[Any, ...]] = [
        (),
        (BRAND,),
        (I1,),
        (I2, L0),
        (("channel", 1, ["H1"]),),
        (("product", 2, [None]),),
    ]
    held: list[tuple[Any, ...]] = [
        *((BRAND, L0), (I2,), (I1, ("customer", 1, ["C0"])), (("product", 2, [None]),), (("location", 2, ["LO2-0"]),)),
        *((("product", 3, ["PR3-0"]), ("channel", 1, ["H0"])), (("product", 1, ["I0", "I4"]), BRAND), ()),
    ]

    async def scenario(g: Grid) -> None:
        ends: dict[str, int] = {}
        for _ in range(4):
            plan, forecast = await planned(g, zero=["I1"]), numbers_of(["I1"])
            locks: list[tuple[dict[str, Any], Cells]] = []
            for _ in range(9):
                weeks = {"first": WEEKS[chance.randrange(HORIZON)].isoformat()}
                if chance.random() < 0.4:
                    scope = chance.choice(held)
                    weeks |= {"last": max(weeks["first"], WEEKS[chance.randrange(HORIZON)].isoformat())}
                    locks.append((await lock(plan, *scope, **weeks), set(plan.cells(*scope, **weeks))))
                if locks and chance.random() < 0.15:
                    await unlock(plan, locks.pop(chance.randrange(len(locks)))[0])
                locked = set[tuple[int, int]]().union(*(cells for _, cells in locks))
                rule = chance.choice(["proportional", "equal", "reference"])
                operation = chance.choice(["set_total", "delta", *(["scale"] if rule == "proportional" else [])])
                value = chance.choice([0, 17.3, 5000.25, 1e6]) if operation != "scale" else chance.uniform(0, 3)
                scope, looked = chance.choice(scopes), chance.randint(1, 52)
                weights = sold(min(looked, PAST)) if rule == "reference" else sold()
                body = {"rule": rule, "first": weeks["first"]}
                body |= {"reference_periods": looked} if rule == "reference" else {}
                before, was = [list(row) for row in plan.numbers], await bits(plan)
                preview = await plan.preview(operation, value, *scope, **body)
                answer = await plan.post(operation, value, *scope, **body)
                end = around(plan, locked, forecast, weights, rule, operation, value, *scope, first=weeks["first"])
                ends[end] = ends.get(end, 0) + 1
                if answer.status_code != 202:
                    assert answer.json()["code"] == preview.json()["code"] == end, answer.text
                    continue
                await plan.apply()
                made = (await log(plan))[-1]
                assert (made["status"], made["basis"]) == ("applied", end), (made, body, scope)
                now = await bits(plan)
                for row, week in locked:
                    assert now[row][week] == was[row][week], (row, week)
                await plan.check()

                shown, cells = preview.json(), plan.cells(*scope, first=weeks["first"])
                total = [sum(of[row][week] for row, week in cells) for of in (before, plan.numbers)]
                assert [shown["before"], shown["after"]] == pytest.approx(total, abs=1e-4)
                assert shown["statistical"] == pytest.approx(sum(forecast[row][week] for row, week in cells))
                kept = sum(before[row][week] for row, week in cells if (row, week) in locked)
                assert shown["locked"] == pytest.approx(kept, abs=1e-4)
                assert shown["series_changed"] == made["series"]
                by_row = {row: [week for other, week in cells if other == row] for row, _ in cells}
                closed = {row: sum((row, week) in locked for week in weeks_) for row, weeks_ in by_row.items()}
                assert shown["series"] == len(by_row)
                assert shown["series_locked"] == sum(closed[row] == len(by_row[row]) for row in by_row)
                assert shown["series_partly_locked"] == sum(0 < closed[row] < len(by_row[row]) for row in by_row)
                had, has = (
                    {
                        row
                        for row, weeks_ in by_row.items()
                        if sum(of[row][week] for week in weeks_ if (row, week) not in locked) > 1e-6
                    }
                    for of in (before, plan.numbers)
                )
                assert shown["series_from_zero"] == len(has - had)
                assert shown["series_to_zero"] == len(had - has)
        assert len(ends) >= 4 and sum(ends[one] for one in ends if one in {"consensus", "equal", "history"}) > 12, ends

    grid(scenario)


def test_what_is_free_carries_the_change(grid: Run) -> None:
    """The numbers of 05 §5.6: three series with 50, 30 and 20, the first one locked."""

    async def scenario(g: Grid) -> None:
        weights = sold()
        place = next(
            place
            for place, keys in enumerate(series())
            if weights[place] and any(weights[other] for other in alike(keys) if other != place)
        )
        keys, week = series()[place], {"first": WEEKS[0].isoformat(), "last": WEEKS[0].isoformat()}
        others = [other for other in alike(keys) if other != place]
        line = [(name, 1, [code]) for name, code in keys.items() if name != "location"]
        one = [*line, ("location", 1, [keys["location"]])]
        for operation, value in (("set_total", 1200), ("delta", 200), ("scale", 1.2)):
            for rule in ("proportional", "equal", "reference") if operation != "scale" else ("proportional",):
                plan = await planned(g)
                await plan.edit("set_total", 500, *one, **week)
                for other in others:
                    there = [*line, ("location", 1, [series()[other]["location"]])]
                    await plan.edit("set_total", 500 / len(others), *there, **week)
                await lock(plan, *one, **week)
                made = await edit(plan, operation, value, *line, rule=rule, **week)
                assert made["delta"] == pytest.approx(200), made
                around(plan, {(place, 0)}, numbers(), weights, rule, operation, value, *line, **week)
                assert plan.numbers[place][0] == pytest.approx(500)
                assert sum(plan.numbers[other][0] for other in others) == pytest.approx(700)
                await plan.check()

    grid(scenario)


def alike(keys: dict[str, str]) -> list[int]:
    """The series that differ from this one by their location only."""
    return [
        place
        for place, one in enumerate(series())
        if all(one[name] == code for name, code in keys.items() if name != "location")
    ]


def test_an_edit_that_locks_leave_no_room_for_is_refused(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        made = await lock(plan, I0, first=WEEKS[1].isoformat())
        has = sum(plan.numbers[row][week] for row, week in plan.cells(I0, first=WEEKS[1].isoformat()))
        inside = {"first": WEEKS[2].isoformat()}
        for ask_ in (plan.preview, plan.post):
            refused(await ask_("scale", 2, I0, L0, **inside), 409, "scope_locked")
            found = refused(await ask_("set_total", has - 1, I0), 409, "locks_exceed_total")
            assert found["locked"] == pytest.approx(has)
        # What it has is the lowest total, as a person reads it.
        assert (await plan.preview("set_total", round(has, 6), I0)).status_code == 200
        assert [one["operation"] for one in await log(plan)] == ["lock"]

        # Between the request and its turn, only the worker knows.
        await plan.edit("scale", 1, I1)
        for operation, value, scope, code in (
            ("delta", 5, (I2, L0), "scope_locked"),
            ("delta", -4, (I2, L0), "scope_locked"),
        ):
            assert (await ask_lock(plan, I2)).status_code == 202
            assert (await plan.post(operation, value, *scope)).status_code == 202
            await plan.apply()
            last = (await log(plan))[-1]
            assert (last["status"], last["error_code"], last["series"]) == ("failed", code, None)
            (newest, *_) = (await plan.ask("GET", "/locks")).json()["items"]
            await unlock(plan, newest)
        total = sum(plan.numbers[row][week] for row, week in plan.cells(I2))
        assert (await ask_lock(plan, I2, L0)).status_code == 202
        assert (await plan.post("delta", 1 - total, I2)).status_code == 202
        await plan.apply()
        assert (await log(plan))[-1]["error_code"] == "locks_exceed_total"
        await plan.check()
        await unlock(plan, made)
        await plan.edit("scale", 2, I0)
        await plan.check()

    grid(scenario)


def test_an_edit_waits_for_an_unlock_it_needs(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        made = await lock(plan, I0)
        assert (await ask(plan, f"locks/{made['id']}:unlock", {"reason": "Free"})).status_code == 202
        for ask_ in (plan.preview, plan.post):
            for operation, value in (("scale", 2), ("delta", -1)):
                refused(await ask_(operation, value, I0), 409, "adjustments_pending")
        await plan.apply()
        await plan.edit("scale", 2, I0)
        await plan.check()

    grid(scenario)


def test_an_edit_obeys_the_locks_of_its_place_in_the_log(grid: Run) -> None:
    """Lock, edit, unlock, edit, all asked for before any is applied."""

    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        first = (await ask_lock(plan, I0)).json()
        assert first["status"] == "pending"
        assert (await plan.post("scale", 2, BRAND)).status_code == 202
        assert (await ask(plan, f"locks/{first['id']}:unlock", {"reason": "Free"})).status_code == 202
        assert (await plan.post("scale", 3, BRAND)).status_code == 202
        await plan.apply()
        around(plan, set(plan.cells(I0)), numbers(), sold(), "proportional", "scale", 2, BRAND)
        plan.expect("scale", 3, BRAND)
        await plan.check()
        found = await log(plan)
        assert [(one["operation"], one["status"], one["rule"]) for one in found] == [
            *(("lock", "applied", None), ("scale", "applied", "proportional")),
            *(("unlock", "applied", None), ("scale", "applied", "proportional")),
        ]
        assert [(one["series"], one["delta"], one["value"], one["undoes"]) for one in found[::2]] == [
            *((0, 0, 0, None), (0, 0, 0, 1)),
        ]

    grid(scenario)


@pytest.mark.parametrize("folded", [False, True])
def test_a_replay_with_locks_gives_the_same_bytes(grid: Run, monkeypatch: pytest.MonkeyPatch, folded: bool) -> None:
    cut(monkeypatch, 20)
    monkeypatch.setattr(rules, "FOLD_ROWS", 1 if folded else 10**9)

    async def scenario(g: Grid) -> None:
        plan = await planned(g, zero=["I1"])
        locks: list[dict[str, Any]] = []
        for turn in range(3):
            some = 1 + turn / 7
            for operation, value, scope, body in (
                ("scale", 1.1 * some, (), {}),
                ("set_total", 70010.3 * some, (BRAND,), {"rule": "equal", "first": WEEKS[turn].isoformat()}),
                ("delta", 333.3 * some, (L1,), {"rule": "reference", "reference_periods": 7}),
                ("delta", 9000.7 * some, (I2,), {"rule": "reference"}),
            ):
                made = await edit(plan, operation, value, *scope, **body)
                assert made["status"] == "applied", made
                if len(locks) < 3:
                    scope_ = (I0, L1) if len(locks) % 2 else (("product", 3, ["PR3-0"]), ("customer", 1, ["C1"]))
                    locks.append(await lock(plan, *scope_, last=WEEKS[1 + len(locks)].isoformat()))
                else:
                    await unlock(plan, locks.pop(0))
        for one in locks:
            await unlock(plan, one)
        await lock(plan)  # now everything is locked, and the edits were made before
        before, real = await written(plan), ClickHouse.parquet
        assert bool(await plan.folds()) == folded
        for limits in ("max_threads = 1", "max_block_size = 7, max_threads = 3"):

            async def otherwise(self: ClickHouse, who: Any, sql: str, params: Any = None, by: str = limits) -> bytes:  # noqa: ANN401
                return await real(self, who, f"{sql} SETTINGS {by}", params)

            await plan.lose("plan_edits")
            await plan.lose("plan_folds")
            assert await written(plan) != before
            with monkeypatch.context() as patched:
                patched.setattr(ClickHouse, "parquet", otherwise)
                await plan.replay()
            assert await written(plan) == before

    grid(scenario)


def test_a_lock_stands_on_the_edits_before_it(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        there = await lock(plan, I2)
        before = await plan.everything()
        made = await edit(plan, "scale", 2, BRAND)
        above = await lock(plan, I0, L0)
        found = refused(await plan.ask_undo(made), 409, "adjustment_built_on")
        assert [(one["seq"], one["operation"]) for one in found["adjustments"]] == [(3, "lock")]
        for event in (above, there):  # a lock is unlocked, not undone
            refused(await plan.ask_undo(event), 422, "invalid_adjustment")
        gone = await unlock(plan, above)
        refused(await plan.ask_undo(gone), 422, "invalid_adjustment")
        assert (await plan.ask_undo(made)).status_code == 202
        await plan.apply()
        assert (await log(plan))[-1]["status"] == "applied" and same(await plan.everything(), before)

        # An edit made around a lock is undone while the lock is there: it never touched its cells.
        around_ = await edit(plan, "scale", 2)
        assert (await plan.ask_undo(around_)).status_code == 202
        # And one made before a lock was there, once the lock is gone.
        await plan.apply()
        assert same(await plan.everything(), before)
        await unlock(plan, there)
        await plan.edit("scale", 2, I2)
        await plan.check()

    grid(scenario)


def test_a_stale_lock_is_refused(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        await plan.edit("scale", 2, I0)
        found = refused(await ask_lock(plan, BRAND, base_seq=0), 409, "adjustment_stale")
        assert found["current"] == pytest.approx(sum(plan.numbers[row][week] for row, week in plan.cells(BRAND)))
        assert [one["seq"] for one in found["adjustments"]] == [1]
        await lock(plan, I2, base_seq=0)  # elsewhere
        await lock(plan, I2, L0, base_seq=0)  # and over a lock, which changed no number
        # A total over a lock that its author had not seen: with it, what is free gets something else.
        found = refused(await plan.post("set_total", 10**6, I2, base_seq=1), 409, "adjustment_stale")
        assert [one["operation"] for one in found["adjustments"]] == ["lock", "lock"]
        refused(await ask_lock(plan, ("product", 1, ["NO"])), 422, "invalid_adjustment")
        refused(await ask_lock(plan, I0, first="1999-01-01", last="1999-02-01"), 422, "invalid_adjustment")

    grid(scenario)


def test_who_locks_and_unlocks(grid: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        for role in ("viewer", "approver", "contributor"):
            assert (await ask_lock(plan, I0, role=role)).status_code == 403
        twice = [await ask_lock(plan, I0, base_seq=0, key="again") for _ in range(2)]
        assert twice[0].json() == twice[1].json() and twice[0].status_code == 202
        made = twice[0].json()
        assert (await ask(plan, f"locks/{made['id']}:unlock", {"reason": "x"}, "viewer")).status_code == 403
        found = (await plan.ask("GET", "/locks", "viewer")).json()
        assert [one["id"] for one in found["items"]] == [made["id"]] and found["next_cursor"] is None
        await plan.apply()
        # Another planner than its author unlocks it, once.
        path, body = f"/v1/plan-versions/{plan.id}/locks/{made['id']}:unlock", {"reason": "On leave"}
        other = g.api.caller(g.acme, (PLANNER,)) | {"x-test-user": "user-2"}
        assert (await g.api.http.post(path, headers=other, json=body)).status_code == 202
        refused(await ask(plan, f"locks/{made['id']}:unlock", body), 422, "invalid_adjustment")
        assert (await plan.ask("GET", "/locks")).json()["items"] == []
        first, last = await log(plan)
        assert first["created_by"] != last["created_by"] and last["reason"] == "On leave"
        refused(await ask(plan, f"locks/{last['id']}:unlock", body), 404, "adjustment_not_found")
        await plan.apply()

        monkeypatch.setattr(lock_rules, "MAX_LOCKS", 2)
        await lock(plan, I0)
        kept = await lock(plan, I1)
        refused(await ask_lock(plan, I2), 409, "too_many_locks")
        await unlock(plan, kept)
        await lock(plan, I2)
        monkeypatch.setattr(lock_rules, "MAX_LOCKS", 200)
        monkeypatch.setattr(lock_rules, "MAX_CHARACTERS", 10)
        refused(await ask_lock(plan, I1), 409, "too_many_locks")

        # Only a draft is locked, and a version in review keeps its locks.
        headers = g.api.caller(g.acme, (PLANNER,)) | {"If-Match": "*"}
        assert (await g.api.http.post(f"/v1/plan-versions/{plan.id}:submit", headers=headers)).status_code == 200
        refused(await ask_lock(plan, I1), 409, "plan_version_wrong_state")
        (newest, *_) = (await plan.ask("GET", "/locks")).json()["items"]
        refused(await ask(plan, f"locks/{newest['id']}:unlock", body), 409, "plan_version_wrong_state")
        # Another tenant finds none of it.
        for method, url in (("GET", "locks"), ("POST", "grid:locks")):
            body = {"json": {"rows": [{"hierarchy": "product", "level": 1}]}} if method == "POST" else {}  # type: ignore[dict-item]
            answer = await g.ask(method, f"/plan-versions/{plan.id}/{url}", tenant=g.other, **body)
            assert answer.status_code == 404

    grid(scenario)


def test_the_database_unlocks_once_and_keeps_locks_empty(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        made = await lock(plan, I0)
        await unlock(plan, made)
        copy = (
            "INSERT INTO planning.adjustments (tenant_id, id, plan_version_id, seq, base_seq, operation, value, scope, "
            "first_period, last_period, reason, created_by, undoes) SELECT tenant_id, gen_random_uuid(), "
            "plan_version_id, 3, 2, $2, $3, scope, first_period, last_period, reason, created_by, $4 "
            "FROM planning.adjustments WHERE id = $1"
        )
        for operation, value, undoes, error in (
            ("unlock", 0.0, 1, asyncpg.UniqueViolationError),
            ("unlock", 0.0, None, asyncpg.CheckViolationError),
            ("lock", 0.0, 1, asyncpg.CheckViolationError),
            ("lock", 5.0, None, asyncpg.CheckViolationError),
        ):
            with pytest.raises(error):
                await g.admin.execute(copy, uuid.UUID(made["id"]), operation, value, undoes)

    grid(scenario)


def test_the_grid_says_what_is_locked(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)

        async def shown(*rows: tuple[str, int], **body: Any) -> dict[str, Any]:  # noqa: ANN401
            sent = {"rows": [{"hierarchy": name, "level": level} for name, level in rows], "limit": 200, **body}
            answer = await plan.ask("POST", "/grid:locks", "viewer", json=sent)
            assert answer.status_code == 200, answer.text
            return answer.json()  # type: ignore[no-any-return]

        found = await shown(("product", 1))
        assert (found["rows"], found["seq"], len(found["periods"])) == ([], 0, HORIZON)
        scopes = [
            ((BRAND, L0), {"last": WEEKS[2].isoformat()}),
            ((("product", 2, [None]),), {}),
            ((("location", 2, ["LO2-0"]), ("channel", 1, ["H1"])), {"first": WEEKS[1].isoformat()}),
        ]
        locked: Cells = set()
        for scope, weeks in scopes:
            await lock(plan, *scope, **weeks)
            locked |= set(plan.cells(*scope, **weeks))

        def wanted(name: str, level: int, among: Cells, places: list[list[int]]) -> dict[str | None, Any]:
            rows_: dict[str | None, Any] = {}
            for code in {node(name, keys[name], level) for keys in series()}:
                inside = [row for row, keys in enumerate(series()) if node(name, keys[name], level) == code]
                counts = [[sum((row, week) in among for week in part) for row in inside] for part in places]
                whole = [sum(one == len(part) for one in each) for part, each in zip(places, counts, strict=True)]
                some = [sum(0 < one < len(part) for one in each) for part, each in zip(places, counts, strict=True)]
                if any(whole) or any(some):
                    rows_[code] = (whole, some)
            return rows_

        def of(answer: dict[str, Any]) -> dict[str | None, Any]:
            return {row["code"]: (row["locked"], row["partly"]) for row in answer["rows"]}

        each = [[week] for week in range(HORIZON)]
        for name, level in (("product", 1), ("product", 2), ("product", 8), ("location", 1), ("channel", 1)):
            assert of(await shown((name, level))) == wanted(name, level, locked, each), (name, level)
        months = await shown(("product", 1), bucket="month")
        places = [
            [place for place, week in enumerate(WEEKS) if week.replace(day=1).isoformat() == month]
            for month in months["periods"]
        ]
        assert of(months) == wanted("product", 1, locked, places)
        # Inside a row and a filter, as the grid; and page by page, with the grid's cursor.
        inside = await shown(("product", 2), ("location", 1), parents=["PR2-0"], filters=levels(("channel", 1, ["H0"])))
        rows_ = {row for row, _ in plan.cells(BRAND, ("channel", 1, ["H0"]))}
        assert of(inside) == wanted("location", 1, {cell for cell in locked if cell[0] in rows_}, each)
        pages, cursor = {}, None
        while True:
            page = (await g.query([("product", 1)], plan.id, limit=3, cursor=cursor)).json()
            part = of(await shown(("product", 1), limit=3, cursor=cursor))
            assert set(part) <= {row["code"] for row in page["rows"]}
            pages |= part
            cursor = page["next_cursor"]
            if cursor is None:
                break
        assert pages == wanted("product", 1, locked, each)

    grid(scenario)


async def holding(plan: Plan, *scope: Any, role: str = "viewer", **body: Any) -> list[dict[str, Any]]:  # noqa: ANN401
    answer = await ask(plan, "locks:query", {"scope": levels(*scope), **body}, role)
    assert answer.status_code == 200, answer.text
    return answer.json()["items"]  # type: ignore[no-any-return]


def test_a_cell_names_the_locks_that_hold_it(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        weeks = [week.isoformat() for week in WEEKS]
        # Items and places that no series has together: their scopes meet, and no series is in both.
        combinations = [
            (item, place, customer, channel)
            for item in MEMBERS["product"]
            for place in MEMBERS["location"]
            for customer in MEMBERS["customer"]
            for channel in MEMBERS["channel"]
        ]
        sold_ = {tuple(keys.values()) for keys in series()}
        item, place, customer, channel = next(one for one in combinations if one not in sold_)
        apart = (
            (("product", 1, [item]), ("location", 1, [place])),
            (("customer", 1, [customer]), ("channel", 1, [channel])),
        )
        region, outside = ("location", 2, ["LO2-0"]), ("product", 2, [None])
        # The same between a region and a product: this one is sold to this customer in the other region only.
        far = ("location", 2, ["LO2-1"])
        product = next(
            (("product", 1, [one[0]]), ("customer", 1, [one[2]]), ("channel", 1, [one[3]]))
            for one in combinations
            if one not in sold_ and one[1] == "L2"
        )
        assert plan.cells(*product) and not plan.cells(far, *product)
        locks: list[tuple[tuple[Any, ...], dict[str, str]]] = [
            ((), {"first": weeks[2], "last": weeks[2]}),  # the whole plan
            ((I0,), {}),
            ((BRAND,), {"last": weeks[1]}),
            ((region,), {"first": weeks[1]}),
            ((outside,), {}),
            (apart[0], {}),
            ((far,), {}),
            ((BRAND, L0, ("channel", 1, ["H1"])), {}),
        ]
        cells: list[tuple[tuple[Any, ...], dict[str, str]]] = [
            ((), {}),
            ((I0,), {"first": weeks[0], "last": weeks[0]}),
            ((I0,), {"first": weeks[1], "last": weeks[1]}),
            ((I2,), {"first": weeks[1], "last": weeks[2]}),
            ((BRAND,), {"first": weeks[2]}),
            ((L0,), {"last": weeks[0]}),
            ((("location", 1, ["L2"]),), {"first": weeks[1], "last": weeks[1]}),
            ((outside, ("location", 2, ["LO2-1"])), {"last": weeks[0]}),
            ((("product", 8, [None]),), {}),
            (apart[1], {"last": weeks[0]}),
            (product, {}),
            ((I0, *apart[1]), {}),
            ((*apart[0], *apart[1]), {}),  # no series at all: not even the lock of the whole plan
        ]
        assert plan.cells(*apart[0]) and plan.cells(*apart[1]) and not plan.cells(*apart[0], *apart[1])
        held: list[list[int]] = [[] for _ in cells]
        made = []
        for lock_scope, lock_weeks in locks:
            one = await lock(plan, *lock_scope, **lock_weeks)
            among = set(plan.cells(*lock_scope, **lock_weeks))
            for number, (scope, periods) in enumerate(cells):
                above = [one_ for one_ in scope if one_[2] == [None]]  # not a filter of the grid, but a row to open
                body = {
                    "rows": [{"hierarchy": name, "level": level} for name, level, _ in (*above, L0)],
                    "parents": [None for _ in above],
                    "filters": levels(*(one_ for one_ in scope if one_ not in above)),
                    **periods,
                }
                marks = await plan.ask("POST", "/grid:locks", "viewer", json=body)
                assert marks.status_code == 200, marks.text
                found = [lock_["seq"] for lock_ in await holding(plan, *scope, **periods)]
                wanted = [one["seq"]] if among & set(plan.cells(*scope, **periods)) else []
                assert found == wanted and bool(marks.json()["rows"]) == bool(wanted), (lock_scope, scope, periods)
                held[number] += wanted
            made.append(one)
            await unlock(plan, one)
        # All of them at once: each keeps its own answer, the newest first, as the list has them.
        again = [await lock(plan, *scope, **periods) for scope, periods in locks]
        new = {old["seq"]: one["id"] for old, one in zip(made, again, strict=True)}
        for (scope, periods), seqs in zip(cells, held, strict=True):
            found = await holding(plan, *scope, **periods)
            assert [one["id"] for one in found] == [new[seq] for seq in reversed(seqs)], (scope, periods)
        assert await holding(plan) == (await plan.ask("GET", "/locks")).json()["items"]
        assert held[-1] == [] and any(0 < len(one) < len(locks) for one in held)

    grid(scenario)


def test_what_is_in_force_now_is_named(grid: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        # A lock that waits for the worker is named, as in the list, and one that was taken away is not.
        waits = (await ask_lock(plan, BRAND)).json()
        assert [(one["id"], one["status"]) for one in await holding(plan, I0)] == [(waits["id"], "pending")]
        assert (await ask(plan, f"locks/{waits['id']}:unlock", {"reason": "x"})).status_code == 202
        assert await holding(plan, I0) == []
        await plan.apply()

        # Only locks that may hold the cell cost a query of the store.
        await lock(plan, I0)

        async def none(*_: object) -> int:
            raise AssertionError("the store was asked")

        with monkeypatch.context() as patched:
            patched.setattr(grid_reads, "read_covering", none)
            assert await holding(plan, I2) == []

        for body in ({"first": "2199-01-01"}, {"scope": [{"hierarchy": "product", "level": 1, "codes": [None, "I0"]}]}):
            refused(await ask(plan, "locks:query", {"scope": [], **body}, "viewer"), 422, "invalid_adjustment")
        found = await g.ask("POST", f"/plan-versions/{plan.id}/locks:query", tenant=g.other, json={"scope": []})
        assert found.status_code == 404

        # As many as a version can have: the last bit of the number is a lock like the others.
        copy = (
            "INSERT INTO planning.adjustments (tenant_id, id, plan_version_id, seq, base_seq, operation, value, scope, "
            "first_period, last_period, reason, created_by) SELECT tenant_id, gen_random_uuid(), plan_version_id, "
            "$2, seq, operation, value, scope, first_period, last_period, reason, created_by "
            "FROM planning.adjustments WHERE plan_version_id = $1 AND seq = 3"
        )
        await g.admin.executemany(copy, [(uuid.UUID(plan.id), seq) for seq in range(4, 202)])
        last = await lock(plan, I1)
        assert len(await holding(plan)) == lock_rules.MAX_LOCKS
        assert [one["id"] for one in await holding(plan, I1)] == [last["id"]]

        # Also of a plan that is published.
        for move, role in (("submit", PLANNER), ("publish", APPROVER)):
            headers = g.api.caller(g.acme, (role,)) | {"If-Match": "*"}
            moved = await g.api.http.post(f"/v1/plan-versions/{plan.id}:{move}", headers=headers)
            assert moved.status_code == 200, moved.text
        assert [one["id"] for one in await holding(plan, I1)] == [last["id"]]

        # Of a run with several demand types, each is asked about by itself.
        plan.id = await g.plan(await g.run(demand_types=("order", "shipment")))
        await g.load(plan.id)
        made = await lock(plan, I0, demand_type="order")
        assert [one["id"] for one in await holding(plan, BRAND, demand_type="order")] == [made["id"]]
        assert await holding(plan, BRAND, demand_type="shipment") == []
        refused(await ask(plan, "locks:query", {"scope": []}, "viewer"), 422, "demand_type_required")

    grid(scenario)


def test_a_copy_keeps_locks_in_their_places(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        await unlock(plan, await lock(plan, I2))  # nothing came between: it is left out
        gone = await lock(plan, I0)
        await edit(plan, "set_total", 90000, BRAND, rule="equal")
        await unlock(plan, gone)
        await edit(plan, "scale", 1.5, L0)
        last = await lock(plan, I1, first=WEEKS[1].isoformat())
        await edit(plan, "delta", 700, BRAND)
        await edit(plan, "delta", -50, I2)
        for newer, factor in ((None, 1), (await publish(g, rows(2)), 2)):
            copy = await copied(plan, newer, numbers(factor))
            found = await log(copy)
            assert [(one["operation"], one["undoes"], one["carried_from"]) for one in found] == [
                *(("lock", None, 3), ("set_total", None, 4), ("unlock", 1, 5), ("scale", None, 6)),
                *(("lock", None, 7), ("delta", None, 8), ("delta", None, 9)),
            ]
            assert {one["status"] for one in found} == {"applied"}
            weights = sold()
            around(copy, set(plan.cells(I0)), numbers(factor), weights, "equal", "set_total", 90000, BRAND)
            copy.expect("scale", 1.5, L0)
            locked = set(plan.cells(I1, first=WEEKS[1].isoformat()))
            around(copy, locked, numbers(factor), weights, "proportional", "delta", 700, BRAND)
            copy.expect("delta", -50, I2)
            await copy.check()
            if newer is None:
                assert same(await copy.everything(), await plan.everything()) and await report(copy) == []
            (held,) = (await copy.ask("GET", "/locks")).json()["items"]
            assert held["carried_from"] == last["seq"]
            refused(await copy.preview("scale", 2, I1, first=WEEKS[2].isoformat()), 409, "scope_locked")

        # On a run that starts later, a lock holds the periods that are left; one with none is in the report.
        plan = await planned(g)
        await lock(plan, I0, last=WEEKS[1].isoformat())
        await lock(plan, I1, last=WEEKS[-1].isoformat())
        copy = await copied(plan, await publish(g, rows(later=2)), numbers())
        assert [(one["operation"], one["error_code"]) for one in await report(copy)] == [("lock", "periods_gone")]
        (held,) = (await copy.ask("GET", "/locks")).json()["items"]
        assert held["carried_from"] == 2
        refused(await copy.preview("scale", 2, I1, last=WEEKS[-1].isoformat()), 409, "scope_locked")
        assert (await copy.preview("scale", 2, I0)).status_code == 200

        # So is one whose series the run does not have. The unlock of a lock that failed is no failure of its own.
        plan = await planned(g)
        gone = await lock(plan, I0, last=WEEKS[1].isoformat())
        await edit(plan, "scale", 2, I2)
        await unlock(plan, gone)
        await lock(plan, I1)
        left = [row for row in rows(later=2) if row["item_code"] != "I1"]
        copy = await copied(plan, await publish(g, left), numbers())
        assert [(one["operation"], one["status"], one["error_code"]) for one in await log(copy)] == [
            *(("lock", "failed", "periods_gone"), ("scale", "applied", None)),
            *(("unlock", "applied", None), ("lock", "failed", "nothing_to_spread")),
        ]
        assert (await copy.ask("GET", "/locks")).json()["items"] == []

    grid(scenario)


def test_locks_may_name_more_codes_than_an_address_has_room_for(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await planned(g)
        for place in range(8):
            many = [f"{place}-{code:03d}-{'x' * 45}" for code in range(198)]
            await lock(plan, ("product", 1, ["I0", "I3", *many]), ("location", 1, [f"L{place % 2}"]))
        locked = set(plan.cells(("product", 1, ["I0", "I3"]), ("location", 1, ["L0", "L1"])))
        around(plan, locked, numbers(), sold(), "proportional", "scale", 2)
        made = await edit(plan, "scale", 2)
        assert made["status"] == "applied", made
        await plan.check()

    grid(scenario)


def test_edits_without_locks_run_the_same_query(grid: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    """An edit that meets no lock sends what it sends in a plan without any."""
    cut(monkeypatch, 20)

    async def scenario(g: Grid) -> None:
        sent: list[list[tuple[str, dict[str, str]]]] = []
        real = ClickHouse._send
        for locked in (False, True):
            plan = await planned(g)
            if locked:
                await lock(plan, I2)
                await unlock(plan, await lock(plan, I0))
            queries: list[tuple[str, dict[str, str]]] = []

            async def noted(self: ClickHouse, who: Any, sql: str, params: Any, *args: Any, **options: Any) -> Any:  # noqa: ANN401
                one = {name: str(value) for name, value in (params or {}).items()}
                for name in ("version", "run", "seq", "folded"):  # each plan's own
                    one.pop(name, None)
                queries.append((sql, one))  # noqa: B023 - used before the next one is made
                return await real(self, who, sql, params, *args, **options)

            with monkeypatch.context() as patched:
                patched.setattr(ClickHouse, "_send", noted)
                for operation, value, rule in (
                    *(("scale", 2, "proportional"), ("set_total", 900, "equal"), ("set_total", 700, "reference")),
                    *(("set_total", 0, "proportional"), ("set_total", 50, "proportional")),
                ):
                    assert (await plan.preview(operation, value, BRAND, rule=rule)).status_code == 200
                    assert (await edit(plan, operation, value, BRAND, rule=rule))["status"] == "applied"
            sent.append(queries)
        assert len(sent[0]) > 50 and sent[0] == sent[1]
        assert not any("held" in params for _, params in sent[0])

    grid(scenario)
