"""Plan versions live (issue #109, 05-planning-engine §5.3): edits made through one API process reach the viewers of
another, and people see each other. The grid is that of `test_plan_grid.py`, the edits those of
`test_plan_adjustments.py`. Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from live_support import Tab, tab
from pydantic import SecretStr
from test_plan_adjustments import PLANNER, Plan, Run
from test_plan_grid import Grid, build

from horizon.core import live as hubs
from horizon.entrypoints.api import create_app

pytestmark = [pytest.mark.integration, pytest.mark.slow]

WHERE = ("product", 1, ["I1"])
CELL = {"path": [{"hierarchy": "product", "level": 1, "code": "I1"}], "start": "2026-01-05"}


@asynccontextmanager
async def process(g: Grid, **changes: Any) -> AsyncIterator[FastAPI]:  # noqa: ANN401
    """One more API process on the stores of the first one, whose settings only the module's fixture could load."""
    app = create_app(g.api.app.state.settings.model_copy(update=changes))
    async with app.router.lifespan_context(app):
        app.state.rate_limiter = None
        yield app


@asynccontextmanager
async def open_plan(app: FastAPI, plan: Plan, user: str, *roles: str) -> AsyncIterator[Tab]:
    async with tab(app, plan.grid.acme, user, *roles) as one:
        await one.say(type="subscribe", topic=topic(plan))
        await one.state()
        yield one


def topic(plan: Plan) -> str:
    return f"plan_version:{plan.id}"


@pytest.fixture(scope="module")
def grid(file_stack: Any) -> Iterator[Run]:  # noqa: ANN401
    with asyncio.Runner() as runner:
        opened = AsyncExitStack[Any]()
        try:
            made = runner.run(build(file_stack, opened))
            made.api.app.state.rate_limiter = None
            yield lambda scenario: runner.run(scenario(made))  # type: ignore[arg-type]
        finally:
            runner.run(opened.aclose())


@pytest.fixture
def no_sweep(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only a hint, or work that goes on, has a plan read again."""
    monkeypatch.setattr(hubs, "SWEEP", 3600.0)


@pytest.mark.usefixtures("no_sweep")
def test_an_edit_made_in_one_process_reaches_a_viewer_of_another(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await Plan.new(g)
        async with process(g) as elsewhere, open_plan(elsewhere, plan, "reader") as reader:
            await asyncio.sleep(0.5)  # the other process hears the tenant now
            assert (await plan.post("scale", 2, WHERE)).status_code == 202
            assert (await reader.state(seq=1))["settled"] == 0  # known before it is applied
            await plan.apply()  # by a worker, which tells nobody
            assert (await reader.state(settled=1))["status"] == "draft"
            for path, status in ((":submit", "in_review"), (":reopen", "draft")):
                role = PLANNER if path == ":submit" else "approver"
                url = f"/v1/plan-versions/{plan.id}{path}"
                caller = g.api.caller(g.acme, (role,)) | {"If-Match": "*"}
                moved = await g.api.http.post(url, headers=caller)
                assert moved.status_code == 200, moved.text
                await reader.state(status=status)
            # A state is sent once: nothing twice, and nothing goes back.
            states = [(one["seq"], one["settled"], one["status"]) for one in reader.all if one["type"] == "state"]
            assert all(one != other for one, other in pairwise(states))
            assert [one[:2] for one in states] == sorted(one[:2] for one in states)

    grid(scenario)


@pytest.mark.usefixtures("no_sweep")
def test_locks_and_undos_are_changes_too(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await Plan.new(g)
        async with open_plan(g.api.app, plan, "reader") as reader:
            edit = await plan.edit("scale", 2, WHERE)
            await reader.state(settled=1)
            await plan.undo(edit)
            await reader.state(settled=2)
            scope = [{"hierarchy": "product", "level": 1, "codes": ["I2"]}]
            body = {"scope": scope, "base_seq": 2, "reason": "Agreed"}
            lock = await plan.ask("POST", "/locks", json=body)
            assert lock.status_code == 202, lock.text
            await reader.state(seq=3)
            unlock = await plan.ask("POST", f"/locks/{lock.json()['id']}:unlock", json={"reason": "Not any more"})
            assert unlock.status_code == 202, unlock.text
            await reader.state(seq=4)

    grid(scenario)


def test_a_viewer_who_comes_back_gets_what_they_missed(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await Plan.new(g)
        async with open_plan(g.api.app, plan, "reader") as reader:
            assert reader.all[-1]["seq"] == 0
        for _ in range(3):
            await plan.edit("scale", 2, WHERE)
        async with open_plan(g.api.app, plan, "reader") as reader:
            first = next(one for one in reader.all if one["type"] == "state")
            assert (first["seq"], first["settled"]) == (3, 3)

    grid(scenario)


@pytest.mark.parametrize("cache", [None, SecretStr("redis://127.0.0.1:1/0")])
def test_without_valkey_changes_arrive_at_the_sweep_and_nobody_is_shown(
    grid: Run, monkeypatch: pytest.MonkeyPatch, cache: SecretStr | None
) -> None:
    monkeypatch.setattr(hubs, "SWEEP", 0.5)

    async def scenario(g: Grid) -> None:
        plan = await Plan.new(g)
        async with (
            process(g, cache_url=cache) as elsewhere,
            open_plan(elsewhere, plan, "reader") as reader,
            open_plan(elsewhere, plan, "other"),
        ):
            assert (await plan.post("scale", 2, WHERE)).status_code == 202
            await reader.state(seq=1)
            assert not any(one["type"] == "presence" and one["people"] for one in reader.all)

    grid(scenario)


@pytest.mark.usefixtures("no_sweep")
def test_two_planners_at_once_are_ordered_by_seq(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await Plan.new(g)
        async with (
            process(g) as elsewhere,
            open_plan(g.api.app, plan, "ana", PLANNER) as ana,
            open_plan(elsewhere, plan, "bruno", PLANNER) as bruno,
        ):
            await asyncio.sleep(0.5)

            async def post(app: FastAPI, operation: str, value: float, seen: int) -> httpx.Response:
                transport = httpx.ASGITransport(app=app)
                body = {
                    "operation": operation,
                    "value": value,
                    "scope": [{"hierarchy": "product", "level": 1, "codes": ["I1"]}],
                    "reason": "A test",
                    "base_seq": seen,
                }
                async with httpx.AsyncClient(transport=transport, base_url="http://api") as http:
                    path = f"/v1/plan-versions/{plan.id}/adjustments"
                    return await http.post(path, json=body, headers=g.api.caller(g.acme, (PLANNER,)))

            # Two totals of the same cell, by two people who saw the same numbers: one of them counts.
            totals = await asyncio.gather(post(g.api.app, "set_total", 1000, 0), post(g.api.app, "set_total", 2000, 0))
            assert sorted(one.status_code for one in totals) == [202, 409], [one.text for one in totals]
            refused = next(one.json() for one in totals if one.status_code == 409)
            kept = next(one.json() for one in totals if one.status_code == 202)
            assert refused["code"] == "adjustment_stale"
            assert [one["id"] for one in refused["adjustments"]] == [kept["id"]]  # who was first, and with what
            # Two amounts: both count, in the order of `seq`, whoever saw what.
            deltas = await asyncio.gather(post(g.api.app, "delta", 30, 0), post(g.api.app, "delta", 12, 0))
            assert [one.status_code for one in deltas] == [202, 202]
            assert sorted(one.json()["seq"] for one in deltas) == [2, 3]
            await plan.apply()
            assert (await ana.state(settled=3))["seq"] == (await bruno.state(settled=3))["seq"] == 3
            assert sum((await plan.consensus("product", 1))["I1"]) == pytest.approx(kept["value"] + 42, rel=1e-6)

    grid(scenario)


@pytest.mark.usefixtures("no_sweep")
def test_a_demand_review_that_is_set_and_signed_is_told(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await Plan.new(g)
        owners = [await member(g, name, "approver") for name in ("carla", "davi")]
        async with open_plan(g.api.app, plan, "reader") as reader:
            assert reader.all[-1]["reviewed_at"] is None
            due = (datetime.now(UTC) + timedelta(days=2)).isoformat()
            made = await plan.ask("PUT", "/demand-review", json={"owners": owners, "due_at": due})
            assert made.status_code == 200, made.text
            set_at = (await reader.hear(lambda one: one.get("reviewed_at") is not None))["reviewed_at"]
            url = f"/v1/plan-versions/{plan.id}/demand-review:sign-off"
            caller = g.api.caller(g.acme, ("approver",)) | {"If-Match": "*", "x-test-user": owners[0]}
            signed = await g.api.http.post(url, headers=caller, json={"seq": 0})
            assert signed.status_code == 200, signed.text
            assert (await reader.hear(lambda one: one.get("reviewed_at", set_at) != set_at))["status"] == "draft"

    grid(scenario)


async def member(g: Grid, name: str, role: str = PLANNER) -> str:
    user = f"{name}-{uuid.uuid4().hex[:8]}"
    await g.admin.execute(
        "INSERT INTO tenancy.members (tenant_id, id, user_id, email, roles, state) "
        "VALUES ($1, $2, $3, $4, $5, 'active')",
        g.acme.tenant_id,
        uuid.uuid4(),
        user,
        f"{user}@example.test",
        [role],
    )
    return user


def test_people_see_each_other_come_move_edit_and_go(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await Plan.new(g)
        ana, bruno = await member(g, "ana"), await member(g, "bruno")
        async with process(g) as elsewhere, open_plan(g.api.app, plan, ana) as first:
            async with open_plan(elsewhere, plan, bruno) as second:
                found = await first.people(lambda people: len(people) == 1)
                assert found["people"] == [
                    {"user_id": bruno, "email": f"{bruno}@example.test", "editing": False, "at": None}
                ]
                assert found["count"] == 1  # nobody is shown to themselves
                await second.people(lambda people: [one["user_id"] for one in people] == [ana])
                await second.say(type="presence", topic=topic(plan), at=CELL, editing=False)
                await first.people(lambda people: [one["at"] for one in people] == [CELL])
                await second.say(type="presence", topic=topic(plan), at=CELL, editing=True)
                await first.people(lambda people: [one["editing"] for one in people] == [True])
                async with open_plan(g.api.app, plan, bruno):  # a second tab is the same person
                    await asyncio.sleep(1.5)
            await first.people(lambda people: people == [])  # both tabs are closed: gone at once
            assert all(len(one["people"]) <= 1 for one in first.all if one["type"] == "presence")
            # Valkey holds ids and codes, never an address.
            cache = g.api.app.state.live._client
            held = b"".join(
                [b"".join(await cache.hvals(key)) async for key in cache.scan_iter(match=f"*:live:*:{plan.id}")]
            )
            assert ana.encode() in held and b"@" not in held

    grid(scenario)


def test_a_connection_that_was_lost_is_shown_until_its_last_sign_is_old(
    grid: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hubs, "BEAT", 0.4)

    async def scenario(g: Grid) -> None:
        plan = await Plan.new(g)
        ana, bruno = await member(g, "ana"), await member(g, "bruno")
        async with open_plan(g.api.app, plan, ana) as first, process(g) as elsewhere:
            async with open_plan(elsewhere, plan, bruno):
                await first.people(lambda people: len(people) == 1)
                monkeypatch.setattr(hubs, "PRESENT_FOR", 1.0)
                await asyncio.sleep(1.5)  # the signs keep coming, now with the shorter time
                hub = elsewhere.state.live
                monkeypatch.setattr(hub, "_commands", None)  # its process dies: no sign, no goodbye
                await first.people(lambda people: people == [])

    grid(scenario)


@pytest.mark.usefixtures("no_sweep")
def test_another_tenant_hears_and_sees_nothing(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        plan = await Plan.new(g)
        ana = await member(g, "ana")
        async with (
            open_plan(g.api.app, plan, ana, PLANNER) as mine,
            tab(g.api.app, g.other, ana, PLANNER) as theirs,  # the same user id, in another tenant
        ):
            await theirs.say(type="subscribe", topic=topic(plan))
            answer = await theirs.hear(lambda one: one["type"] != "ready")
            assert answer == {"type": "error", "topic": topic(plan), "code": "not_found"}
            await theirs.say(type="presence", topic=topic(plan), at=CELL, editing=True)
            await plan.edit("scale", 2, WHERE)
            await mine.state(settled=1)
            # A hint of the other tenant about this plan, forged or not, has nothing read or told.
            g.api.app.state.live.changed(g.other, "plan_version", uuid.UUID(plan.id))
            assert await theirs.quiet(1.5) == []
            assert not any(one["people"] for one in mine.all if one["type"] == "presence")

    grid(scenario)
