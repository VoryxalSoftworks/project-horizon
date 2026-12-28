"""Edits by chance, by every rule (issue #107): the slowest test of `test_plan_rules.py`, in a file of its own so that
another process and another part of `ci` can take it (issue #560). Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import random
from typing import Any

import pytest
from test_plan_adjustments import Run, cut
from test_plan_copies import log
from test_plan_grid import HORIZON, WEEKS, Grid
from test_plan_rules import BRAND, I1, I2, PAST, grid, numbers_of, planned, share, sold

from horizon.modules.planning.domain import edits as rules

__all__ = ["grid"]  # the fixture
pytestmark = [pytest.mark.integration, pytest.mark.slow]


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
