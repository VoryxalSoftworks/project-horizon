"""Locks under edits by chance (issue #506): the slowest test of `test_plan_locks.py`, in a file of its own so that
another process and another part of `ci` can take it (issue #560). Run `make up`, then `pytest -m integration`."""

from __future__ import annotations

import random
from typing import Any

import pytest
from test_plan_adjustments import Run, cut
from test_plan_copies import log
from test_plan_grid import HORIZON, WEEKS, Grid
from test_plan_locks import L0, Cells, around, bits, lock, unlock
from test_plan_rules import BRAND, I1, I2, PAST, grid, numbers_of, planned, sold

from horizon.modules.planning.domain import edits as rules

__all__ = ["grid"]  # the fixture
pytestmark = [pytest.mark.integration, pytest.mark.slow]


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
