"""What a member with a data scope reads and changes (issue #562), through the API and the stores: the plan of
`test_plan_grid.py` and the purchase suggestions of `test_recommendations.py`, whose numbers are known. Every route that
declares `Depends(inside)` has a probe here, and one without fails a test that needs no stack.

Ana sees the items I0 to I3 in the places L0 and L1. Bob sees the customer C0. For the rest, run `make up` first, then
`pytest -m integration`."""

from __future__ import annotations

import asyncio
import io
import re
import urllib.request
import uuid
from collections.abc import Awaitable, Callable, Iterator
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from functools import partial
from typing import Any

import httpx
import pyarrow.parquet as pq
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute, iter_route_contexts
from temporalio.worker import Worker
from test_data_scopes import ask as change_scope
from test_data_scopes import member
from test_grid_ranges import errors_table
from test_ingestion import grants
from test_plan_adjustments import Plan, levels
from test_plan_comments import People
from test_plan_copies import copied, publish, rows
from test_plan_grid import KEYS, MEMBERS, UNPLACED, WEEKS, node, series, tree
from test_plan_locks import lock
from test_recommendations import Shop, opened_shop
from test_upload_routes import until

from horizon.core.http.conventions import calls
from horizon.core.http.data_scope import inside, whole_tenant
from horizon.core.permissions import DEMAND_PLANNER, PLANNING_ADMIN, ROLES, SUPPLY_PLANNER, VIEWER
from horizon.core.settings import load_settings
from horizon.core.temporal import connect
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.runs import GrantRuns
from horizon.entrypoints.api import create_app
from horizon.modules.forecasting import api as forecasting
from horizon.modules.forecasting.domain.runs import RunAccuracy
from horizon.modules.forecasting.infrastructure import accuracy_table
from horizon.modules.forecasting.workflows import export_activities
from horizon.modules.planning.application.export_rows import read_plan_rows

ANA = {"limits": levels(("product", 3, ["PR3-0"]), ("location", 2, ["LO2-0"]))}
BOB = {"limits": levels(("customer", 1, ["C0"]))}
PLANNERS = (VIEWER, DEMAND_PLANNER, SUPPLY_PLANNER, PLANNING_ADMIN)
type Scope = tuple[tuple[str, int, list[str | None]], ...]
MINE: Scope = (("product", 1, ["I0"]), ("location", 1, ["L0"]))
THEIRS: Scope = (("product", 1, ["I7"]), ("location", 1, ["L0"]))
PARTLY: Scope = (("product", 1, ["I0", "I7"]), ("location", 1, ["L0"]))
WIDER: Scope = (("product", 1, ["I0"]),)  # in every place
MARKED = "Only for who sees I7"
# As values of an answer: what is outside Ana's scope, and what was written about it.
LEAKS = re.compile("|".join(f'"{code}"' for code in (*MEMBERS["product"][4:], UNPLACED, "L2")) + "|" + MARKED)


@dataclass
class World:
    shop: Shop
    draft: Plan
    ids: dict[str, str]
    scopes: dict[str, uuid.UUID] = field(default_factory=dict)  # the members
    kept: dict[str, dict[str, Any]] = field(default_factory=dict)  # suggestions, by what they are for

    async def ask(self, method: str, path: str, user: str = "ana", **options: Any) -> httpx.Response:  # noqa: ANN401
        """As a member: `user-1` has no data scope."""
        g = self.shop.grid
        roles = options.pop("roles", PLANNERS)
        headers = g.api.caller(g.acme, roles) | {"x-test-user": user} | options.pop("headers", {})
        return await g.api.http.request(method, f"/v1{path.format(**self.ids)}", headers=headers, **options)

    async def written(self) -> list[Any]:
        """All that a write leaves: what was audited, the events to send, and the suggestions."""
        queries = (
            "SELECT count(*) FROM audit.events",
            "SELECT count(*) FROM core.outbox",
            "SELECT count(*) FROM planning.adjustments",
            "SELECT coalesce(sum(revision), 0) FROM inventory.recommendations",
        )
        return [await self.shop.grid.admin.fetchval(query) for query in queries]


Check = Callable[[Any, Any], bool]  # the answer to Ana, and to who has no scope


@dataclass(frozen=True)
class Read:
    """A request whose answer to Ana has nothing of `LEAKS`, while the one to who has no scope does."""

    path: str
    body: dict[str, Any] | None = None
    params: dict[str, Any] = field(default_factory=dict)
    shows: str = '"I0"'  # in Ana's answer, so that an empty one does not pass
    check: Check | None = None  # for an answer without codes, in place of both
    hidden: str | None = None  # a path about something outside, which is not found
    names: bool = False  # everyone sees the names and codes in it, also of what is outside


def costs(answer: Any) -> dict[str, bool]:  # noqa: ANN401
    """The items of an answer, and whether it says what each costs."""
    found = answer.get("items", [answer])
    return {one["item_code"]: (one["unit_cost"], one["unit_price"]) != (None, None) for one in found}


def of_rows(**more: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"rows": [{"hierarchy": "product", "level": 1}], **more}


ALL = {"limit": 200}
VERSION, RUN = "/plan-versions/{draft}", "/forecast-runs/{run}"
IN_L0 = {"filters": [{"hierarchy": "location", "level": 1, "codes": ["L0"]}]}
READS = {
    "POST /v1/metrics:query": Read(
        "/metrics:query", {"version": 1, "metrics": ["plan_quantity"], "dimensions": ["item"], "limit": 1000}
    ),
    "GET /v1/forecast-runs": Read(
        "/forecast-runs",
        check=lambda own, full: [one["id"] for one in own["items"]] == [r["id"] for r in full["items"]],
    ),
    "GET /v1/forecast-runs/{run_id}": Read(
        RUN, check=lambda own, full: own["accuracy"] is None and full["accuracy"]["wape"] == 0.25
    ),
    "GET /v1/forecast-runs/{run_id}/series": Read(f"{RUN}/series", params=ALL),
    "GET /v1/forecast-runs/{run_id}/series/{series_id}": Read(
        f"{RUN}/series/{{my_series}}",
        check=lambda own, full: own == full and own["series"]["item_code"] == "I0",
        hidden=f"{RUN}/series/{{their_series}}",
    ),
    "GET /v1/forecast-runs/{run_id}/ranges": Read(f"{RUN}/ranges", params={"by": "item"}),
    "GET /v1/forecast-runs/{run_id}/inventory-policies": Read(
        "/forecast-runs/{stocked}/inventory-policies", params=ALL
    ),
    "GET /v1/forecast-runs/{run_id}/inventory-health": Read(
        "/forecast-runs/{stocked}/inventory-health", params={"by": "location"}, shows='"L0"'
    ),
    "GET /v1/forecast-runs/{run_id}/inventory-health/item-locations": Read(
        "/forecast-runs/{stocked}/inventory-health/item-locations", params=ALL
    ),
    "GET /v1/replenishment-calculations": Read(
        "/replenishment-calculations",
        check=lambda own, full: (own["items"][0]["proposed"], full["items"][0]["proposed"]) == (None, 8),
    ),
    "GET /v1/replenishment-calculations/{calculation_id}": Read(
        "/replenishment-calculations/{calculation}",
        check=lambda own, full: own["proposed"] is own["skipped"] is None and full["proposed"] == 8,
    ),
    "GET /v1/recommendations": Read("/recommendations", params={"state": "proposed"}, shows='"I3"'),
    "GET /v1/purchase-releases": Read(
        "/purchase-releases",
        check=lambda own, full: (
            [one["lines"] for one in own["items"]] == [1] and [one["lines"] for one in full["items"]] == [1, 2]
        ),
    ),
    "GET /v1/purchase-releases/{release_id}": Read(
        "/purchase-releases/{mixed_release}",
        check=lambda own, full: (own["lines"], full["lines"]) == (1, 2),
        hidden="/purchase-releases/{their_release}",
    ),
    "GET /v1/purchase-releases/{release_id}/lines": Read(
        "/purchase-releases/{mixed_release}/lines", shows='"I1"', hidden="/purchase-releases/{their_release}/lines"
    ),
    "GET /v1/inventory/policies": Read("/inventory/policies"),
    "POST /v1/plan-versions/{plan_version_id}/comments:query": Read(f"{VERSION}/comments:query", {}),
    "GET /v1/plan-versions/{plan_version_id}/comments/{comment_id}": Read(
        f"{VERSION}/comments/{{my_comment}}",
        check=lambda own, full: own == full and own["text"] == "On mine",
        hidden=f"{VERSION}/comments/{{their_comment}}",
    ),
    "GET /v1/plan-versions/{plan_version_id}/comments/{comment_id}/replies": Read(
        f"{VERSION}/comments/{{my_comment}}/replies",
        check=lambda own, full: own == full and [one["text"] for one in own["items"]] == ["An answer"],
        hidden=f"{VERSION}/comments/{{their_comment}}/replies",
    ),
    "POST /v1/plan-versions/{plan_version_id}/grid:comments": Read(
        f"{VERSION}/grid:comments", of_rows(**IN_L0, codes=["I0", "I7"])
    ),
    "GET /v1/plan-versions/{plan_version_id}/people": Read(
        f"{VERSION}/people", params={"q": "nobody"}, check=lambda own, full: own == full
    ),
    "GET /v1/plan-versions/{plan_version_id}/adjustments": Read(f"{VERSION}/adjustments"),
    "GET /v1/plan-versions/{plan_version_id}/carried-adjustments": Read("/plan-versions/{copy}/carried-adjustments"),
    "POST /v1/plan-versions/{plan_version_id}/grid:query": Read(f"{VERSION}/grid:query", of_rows()),
    "POST /v1/plan-versions/{plan_version_id}/grid:locks": Read(f"{VERSION}/grid:locks", of_rows(codes=["I0", "I7"])),
    "POST /v1/plan-versions/{plan_version_id}/grid:ranges": Read(
        "/plan-versions/{ranged}/grid:ranges", of_rows(codes=["I0", "I7"])
    ),
    "GET /v1/plan-versions/{plan_version_id}/locks": Read(f"{VERSION}/locks"),
    "POST /v1/plan-versions/{plan_version_id}/locks:query": Read(f"{VERSION}/locks:query", {"scope": []}),
    "GET /v1/items": Read(
        "/items",
        params=ALL,
        check=lambda own, full: (
            costs(own) == {item: item in MEMBERS["product"][:4] for item in MEMBERS["product"]}
            and all(costs(full).values())
        ),
        names=True,
    ),
    "GET /v1/items/{item_id}": Read(
        "/items/{their_item}",
        check=lambda own, full: (costs(own), costs(full)) == ({"I7": False}, {"I7": True}),
        names=True,
    ),
    "GET /v1/items/{item_id}/versions": Read(
        "/items/{their_item}/versions",  # the newest first; the placeholder before it never had a cost
        check=lambda own, full: (
            not any(one["unit_cost"] for one in own["items"]) and full["items"][0]["unit_cost"] == {"amount": "2.5"}
        ),
        names=True,
    ),
    "GET /v1/plan-versions": Read(
        "/plan-versions", params=ALL, check=lambda own, full: own == full and len(own["items"]) > 0
    ),
    "GET /v1/plan-versions/{plan_version_id}": Read(VERSION, check=lambda own, full: own == full),
}

Sent = tuple[str, dict[str, Any] | None]  # a path and a body
Write = Callable[[World], list[Sent]]  # requests that name something outside


def edits(path: str, **more: Any) -> Write:  # noqa: ANN401
    return lambda _: [(VERSION + path, {**more, "scope": levels(*scope)}) for scope in (THEIRS, PARTLY, WIDER, ())]


def on(path: str, body: dict[str, Any] | None = None) -> Write:
    return lambda _: [(path, body)]


def decisions(state: str, **more: Any) -> Write:  # noqa: ANN401
    """On one outside, and on one inside with it."""

    def seen(w: World, *names: str) -> dict[str, Any]:
        found = [{"id": w.kept[name]["id"], "revision": w.kept[name]["revision"]} for name in names]
        return {"recommendations": found, **more}

    path = more.pop("path")
    return lambda w: [(path, seen(w, f"their_{state}")), (path, seen(w, f"my_{state}", f"their_{state}"))]


SCALE = {"operation": "scale", "value": 2}
WHY = {"reason": "A test"}
WRITES: dict[str, Write] = {
    "POST /v1/plan-versions/{plan_version_id}/adjustments:preview": edits("/adjustments:preview", **SCALE),
    "POST /v1/plan-versions/{plan_version_id}/adjustments": edits("/adjustments", **SCALE, **WHY, base_seq=1000),
    "POST /v1/plan-versions/{plan_version_id}/adjustments/{adjustment_id}:undo": on(
        f"{VERSION}/adjustments/{{their_edit}}:undo", WHY
    ),
    "POST /v1/plan-versions/{plan_version_id}/locks": edits("/locks", **WHY, base_seq=1000),
    "POST /v1/plan-versions/{plan_version_id}/locks/{lock_id}:unlock": on(
        f"{VERSION}/locks/{{their_lock}}:unlock", WHY
    ),
    "POST /v1/plan-versions/{plan_version_id}/comments": lambda w: [
        *((f"{VERSION}/comments", {"text": "No", "cell": {"scope": levels(*one)}}) for one in (THEIRS, PARTLY, ())),
        (f"{VERSION}/comments", {"text": "No", "adjustment_id": w.ids["their_edit"]}),
        (f"{VERSION}/comments", {"text": "No", "reply_to": w.ids["their_comment"]}),
    ],
    "DELETE /v1/plan-versions/{plan_version_id}/comments/{comment_id}": on(f"{VERSION}/comments/{{their_comment}}"),
    "PUT /v1/recommendations/{recommendation_id}/quantity": lambda w: [
        (f"/recommendations/{w.kept['their_proposed']['id']}/quantity", {"revision": 1, "quantity": 10_000})
    ],
    "POST /v1/recommendations:accept": decisions("proposed", path="/recommendations:accept"),
    "POST /v1/recommendations:reject": decisions("proposed", path="/recommendations:reject", reason="other"),
    "POST /v1/recommendations:reopen": decisions("accepted", path="/recommendations:reopen"),
    "POST /v1/purchase-releases": decisions("accepted", path="/purchase-releases"),
    "PUT /v1/inventory/policies": lambda _: [
        ("/inventory/policies", {"policies": [{**mine, "review_days": 9}, {**theirs, "review_days": 9}]})
        for mine, theirs in (
            ({"item_code": "I0", "location_code": "L0"}, {"item_code": "I7", "location_code": "L0"}),
            ({"item_code": "I0", "location_code": "L1"}, {"item_code": "I0", "location_code": "L2"}),
        )
    ],
}
NOT_FOUND = {"DELETE /v1/plan-versions/{plan_version_id}/comments/{comment_id}": "comment_not_found"}
# Read and written in `test_an_export_has_only_what_is_inside`.
EXPORTS = {
    "POST /v1/plan-versions/{plan_version_id}/exports",
    "GET /v1/exports/{export_id}",
    "GET /v1/exports/{export_id}/download",
}


def routes(app: FastAPI, declared: Callable[..., Any]) -> list[str]:
    """The routes with this declaration, as in the contract."""
    found = []
    for context in iter_route_contexts(app.routes):
        route = context.original_route
        if isinstance(route, APIRoute) and declared in set(calls(route.dependant)):
            found += [f"{method} {context.path}" for method in sorted(context.methods or ()) if method != "HEAD"]
    return found


def test_every_inside_route_has_a_probe() -> None:
    found = routes(create_app(load_settings()), inside)
    assert found and sorted(found) == sorted([*READS, *WRITES, *EXPORTS]), "a route without a probe, or one that went"


async def world_of(stack: Any, opened: AsyncExitStack[Any]) -> World:  # noqa: ANN401 - conftest's FileStack
    s = await opened_shop(stack, opened)
    g = s.grid
    # ---- purchase suggestions: four of Ana's part and four of others
    low = [(item, place) for item in ("I1", "I2", "I3") for place in ("L0",)] + [("I3", "L1")]
    low += [("I5", "L0"), ("I6", "L0"), ("I7", "L0"), ("I6", "L1")]
    await s.stock(dict.fromkeys(low, "0,,,,0"))
    calculation = await s.calculated()
    found = {(one["item_code"], one["location_code"]): one for one in await s.listed()}
    assert set(found) == set(low)

    async def released(*pairs: tuple[str, str]) -> str:
        assert (await s.decide("accept", *(found[pair] for pair in pairs))).status_code == 200
        made = await s.release()
        assert made.status_code == 201, made.text
        id_: str = made.json()["id"]
        return id_

    ids = {"calculation": calculation["id"], "stocked": str(s.run_id)}
    ids["mixed_release"] = await released(("I1", "L0"), ("I5", "L0"))
    ids["their_release"] = await released(("I6", "L0"))
    accepted = await s.decide("accept", found["I2", "L0"], found["I7", "L0"])
    of_item = {one["item_code"]: one for one in accepted.json()["recommendations"]}
    kept = {"my_accepted": of_item["I2"], "their_accepted": of_item["I7"]}
    kept |= {"my_proposed": found["I3", "L0"], "their_proposed": found["I6", "L1"]}
    # The balances left a placeholder of each item and place, without what it costs.
    money = {"unit_cost": {"amount": "2.5"}, "unit_price": {"amount": "4"}}
    known = (await s.ask("GET", "/items", PLANNING_ADMIN, params=ALL)).json()["items"]
    assert [one["item_code"] for one in known] == MEMBERS["product"]
    for one in known:
        body = {"description": one["item_code"], "uom": "UN", **money}
        headers = g.api.caller(g.acme, (PLANNING_ADMIN,)) | {"If-Match": "*"}
        made = await g.api.http.put(f"/v1/items/{one['id']}", json=body, headers=headers)
        assert made.status_code == 200, made.text
        ids["their_item"] = one["id"]  # the last one, I7
    values = [{"item_code": item, "location_code": "L0", "review_days": 3} for item in ("I0", "I7")]
    saved = await s.ask("PUT", "/inventory/policies", json={"policies": values})
    assert saved.status_code == 200, saved.text

    # ---- a run with ranges and an accuracy, and a draft with edits, locks and comments inside and outside
    run = await g.run(errors_table())
    async with g.work.transaction(g.acme) as connection:
        accuracy = RunAccuracy(1, 4, len(series()), 1000.0, 0.25, 0.1, 0.5, 0.2)
        await accuracy_table.record_accuracy(connection, g.acme.tenant_id, run, accuracy)
    ids |= {"run": str(run), "ranged": await g.plan(run)}
    await g.load(ids["ranged"])
    for one in (await s.ask("GET", f"/forecast-runs/{run}/series", VIEWER, params=ALL)).json()["items"]:
        whose = {("I0", "L0"): "my_series", ("I7", "L0"): "their_series"}.get((one["item_code"], one["location_code"]))
        if whose:
            ids[whose] = one["series_id"]
    draft = await Plan.new(g)
    ids["draft"] = draft.id
    w = World(s, draft, ids, kept=kept)
    for whose, scope in (("my", MINE), ("their", THEIRS)):
        ids[f"{whose}_edit"] = (await draft.edit("scale", 2, *scope))["id"]
        ids[f"{whose}_lock"] = (await lock(draft, *scope, last=WEEKS[0].isoformat()))["id"]

    async def comment(text: str, **body: Any) -> str:  # noqa: ANN401
        made = await w.ask("POST", f"{VERSION}/comments", "user-1", json={"text": text, **body})
        assert made.status_code == 201, made.text
        id_: str = made.json()["id"]
        return id_

    ids["my_comment"] = await comment("On mine", cell={"scope": levels(*MINE)})
    await comment("An answer", reply_to=ids["my_comment"])
    ids["their_comment"] = await comment(MARKED, cell={"scope": levels(*THEIRS)})
    await comment(MARKED, reply_to=ids["their_comment"])
    await comment(MARKED, adjustment_id=ids["their_edit"])
    await comment(MARKED, cell={"scope": []})
    ids["copy"] = (await copied(draft, await publish(g, rows(2.0)))).id

    # ---- the members, and a worker for the exports
    for user, limits in (("ana", ANA), ("bob", BOB)):
        w.scopes[user] = await member(g.acme, user, *PLANNERS)
        made = await change_scope(g.api, g.acme, "PUT", w.scopes[user], limits)
        assert made.status_code == 200, made.text
    plan_rows = partial(read_plan_rows, g.work, g.serving.clickhouse, g.serving.identities)
    activities = export_activities.ExportActivities(g.work, g.storage, plan_rows)
    worker = Worker(
        await connect(load_settings()),
        task_queue=forecasting.EXPORT_TASK_QUEUE,
        workflows=list(forecasting.EXPORT_WORKFLOWS),
        activities=[activities.make, activities.finish],
        interceptors=[TenantGrantInterceptor(grants(), GrantRuns.in_postgres(g.work))],
    )
    await opened.enter_async_context(worker)
    return w


Scenario = Callable[[World], Awaitable[None]]


@pytest.fixture(scope="module")
def world(file_stack: Any) -> Iterator[Callable[[Scenario], None]]:  # noqa: ANN401
    with asyncio.Runner() as runner:
        opened = AsyncExitStack[Any]()
        try:
            made = runner.run(world_of(file_stack, opened))
            yield lambda scenario: runner.run(scenario(made))  # type: ignore[arg-type]
        finally:
            runner.run(opened.aclose())


Run = Callable[[Scenario], None]


def refused(answer: httpx.Response, status: int, code: str) -> None:
    assert (answer.status_code, answer.json()["code"]) == (status, code), answer.text


@pytest.mark.integration
@pytest.mark.slow
@pytest.mark.parametrize("route", READS)
def test_a_limited_member_reads_only_what_is_inside(world: Run, route: str) -> None:
    probe, method = READS[route], route.split(" ")[0]

    async def scenario(w: World) -> None:
        body = probe.body
        if route.endswith("metrics:query") and body is not None:
            body = {**body, "plan_version_id": w.ids["draft"]}
        asked: dict[str, Any] = {"params": probe.params, "json": body}
        own, full = [await w.ask(method, probe.path, user, **asked) for user in ("ana", "user-1")]
        assert (own.status_code, full.status_code) == (200, 200), (own.text, full.text)
        if probe.check is not None:
            assert probe.check(own.json(), full.json()), (own.text, full.text)
        else:
            assert LEAKS.search(full.text), "the probe has nothing outside to find"
            assert probe.shows in own.text, own.text
        assert probe.names or not LEAKS.search(own.text), own.text
        if probe.hidden is not None:
            assert (await w.ask(method, probe.hidden, "user-1", **asked)).status_code == 200
            assert (await w.ask(method, probe.hidden, **asked)).status_code == 404

    world(scenario)


@pytest.mark.integration
@pytest.mark.slow
@pytest.mark.parametrize("route", WRITES)
def test_a_write_outside_the_scope_is_refused_and_leaves_nothing(world: Run, route: str) -> None:
    async def scenario(w: World) -> None:
        before = await w.written()
        for path, body in WRITES[route](w):
            answer = await w.ask(route.split(" ")[0], path, json=body)
            if route in NOT_FOUND:
                refused(answer, 404, NOT_FOUND[route])
            else:
                refused(answer, 403, "outside_data_scope")
            assert not LEAKS.search(answer.text), answer.text
        assert await w.written() == before

    world(scenario)


@pytest.mark.integration
@pytest.mark.slow
def test_a_limited_member_is_refused_what_covers_the_whole_tenant(world: Run) -> None:
    async def scenario(w: World) -> None:
        app = w.shop.grid.api.app
        before = await w.written()
        found = routes(app, whole_tenant)
        assert len(found) > 40
        for route in found:
            method, path = route.split(" ")
            path = re.sub(r"\{(\w+)\}", lambda _: str(uuid.uuid4()), path.removeprefix("/v1"))
            headers = {"If-Match": "*", "Idempotency-Key": str(uuid.uuid4())}
            body: dict[str, Any] | None = None if method == "GET" else {}
            answer = await w.ask(method, path, roles=tuple(ROLES), headers=headers, json=body)
            assert (answer.status_code, answer.json().get("code")) == (403, "outside_data_scope"), route
        assert await w.written() == before

    world(scenario)


def inside_numbers(plan: Plan) -> list[tuple[dict[str, str], list[float]]]:
    """The series of Ana's part with their numbers, made here."""
    return [(keys, plan.numbers[place]) for place, keys in _places()]


@pytest.mark.integration
@pytest.mark.slow
def test_sums_are_of_what_is_inside(world: Run) -> None:
    async def scenario(w: World) -> None:
        own = inside_numbers(w.draft)
        weekly = [sum(column) for column in zip(*(numbers for _, numbers in own), strict=True)]
        answer = await w.ask("POST", f"{VERSION}/grid:query", json={"rows": [{"hierarchy": "product", "level": 8}]})
        ((row),) = answer.json()["rows"]
        assert row["consensus"] == pytest.approx(weekly, abs=1e-4)
        assert (row["code"], row["series"]) == ("PR8-0", len(own))

        async def total(metric: str, **more: Any) -> float:  # noqa: ANN401
            sent = {"version": 1, "metrics": [metric], **more}
            found = await w.ask("POST", "/metrics:query", json=sent)
            assert found.status_code == 200, found.text
            ((one),) = found.json()["rows"]
            value: float = one["values"][metric]
            return value

        assert await total("plan_quantity", plan_version_id=w.draft.id) == pytest.approx(sum(weekly), abs=1e-3)
        forecast = sum(place * 10 + lag + 1 for place, _ in _places() for lag in range(len(WEEKS)))
        assert await total("forecast_quantity", run_id=w.ids["run"]) == pytest.approx(forecast)
        assert await total("stock_on_hand") == 4 * 100_000  # of 8 item-locations, 4 have none

        preview = await w.ask("POST", f"{VERSION}/adjustments:preview", json={**SCALE, "scope": levels(*MINE)})
        assert preview.status_code == 200, preview.text

    world(scenario)


def _places() -> list[tuple[int, dict[str, str]]]:
    return [
        (place, keys)
        for place, keys in enumerate(series())
        if node("product", keys["product"], 3) == "PR3-0" and node("location", keys["location"], 2) == "LO2-0"
    ]


@pytest.mark.integration
@pytest.mark.slow
def test_an_export_has_only_what_is_inside(world: Run) -> None:
    async def scenario(w: World) -> None:
        async def exported(user: str) -> dict[str, Any]:
            made = await w.ask("POST", f"{VERSION}/exports", user, json={"format": "parquet"})
            assert made.status_code == 202, made.text

            async def read() -> dict[str, Any]:
                found: dict[str, Any] = (await w.ask("GET", f"/exports/{made.json()['id']}", user)).json()
                return found

            found = await until(read, lambda one: one["status"] != "queued")
            assert found["status"] == "ready", found
            return found

        whole, own = await exported("user-1"), await exported("ana")
        assert own["id"] != whole["id"] and (await exported("ana"))["id"] == own["id"]
        answer = await w.ask("GET", f"/exports/{own['id']}/download")
        assert answer.status_code == 307, answer.text
        with urllib.request.urlopen(answer.headers["Location"], timeout=5) as file:  # noqa: S310 - the local stack
            table = pq.read_table(io.BytesIO(file.read())).to_pylist()
        wanted = {
            (*(keys[name] for name in KEYS), week): number
            for keys, numbers in inside_numbers(w.draft)
            for week, number in zip(WEEKS, numbers, strict=True)
        }
        found = {(*(row[name] for name in KEYS.values()), row["period_start"]): row["consensus"] for row in table}
        assert len(table) == own["rows"] == len(wanted) < whole["rows"]
        assert found == pytest.approx(wanted, abs=1e-5)

        # Not the file of the whole plan, nor of another's part, and not one's own of a scope that changed.
        for path in ("/exports/{}", "/exports/{}/download"):
            refused(await w.ask("GET", path.format(whole["id"])), 404, "export_not_found")
            refused(await w.ask("GET", path.format(own["id"]), "bob"), 404, "export_not_found")
        g = w.shop.grid
        less = {"limits": levels(("product", 1, ["I0"]))}
        assert (await change_scope(g.api, g.acme, "PUT", w.scopes["ana"], less)).status_code == 200
        try:
            refused(await w.ask("GET", f"/exports/{own['id']}/download"), 404, "export_not_found")
        finally:
            assert (await change_scope(g.api, g.acme, "PUT", w.scopes["ana"], ANA)).status_code == 200

    world(scenario)


@pytest.mark.integration
@pytest.mark.slow
def test_who_is_limited_by_customer_sees_no_stock(world: Run) -> None:
    async def scenario(w: World) -> None:
        for path in (
            *("/recommendations", "/purchase-releases", "/inventory/policies"),
            "/forecast-runs/{stocked}/inventory-policies",
            *("/forecast-runs/{stocked}/inventory-health", "/forecast-runs/{stocked}/inventory-health/item-locations"),
        ):
            answer = await w.ask("GET", path, "bob")
            assert (answer.status_code, answer.json()["items"]) == (200, []), answer.text
        stock = await w.ask("POST", "/metrics:query", "bob", json={"version": 1, "metrics": ["stock_on_hand"]})
        assert stock.json()["rows"] == []
        seen = [{"id": w.kept["my_proposed"]["id"], "revision": 1}]
        answer = await w.ask("POST", "/recommendations:accept", "bob", json={"recommendations": seen})
        refused(answer, 403, "outside_data_scope")
        policy = {"item_code": "I0", "location_code": "L0", "review_days": 5}
        answer = await w.ask("PUT", "/inventory/policies", "bob", json={"policies": [policy]})
        refused(answer, 403, "outside_data_scope")
        grid = await w.ask(
            "POST", f"{VERSION}/grid:query", "bob", json={"rows": [{"hierarchy": "customer", "level": 1}]}
        )
        assert [row["code"] for row in grid.json()["rows"]] == ["C0"]

    world(scenario)


@pytest.mark.integration
@pytest.mark.slow
def test_who_does_not_see_a_cell_is_not_told_of_it(world: Run) -> None:
    async def scenario(w: World) -> None:
        for scope, status in ((MINE, 201), (THEIRS, 422)):
            body = {"text": "@[1] look", "mentions": ["ana"], "cell": {"scope": levels(*scope)}}
            answer = await w.ask("POST", f"{VERSION}/comments", "user-1", json=body)
            assert answer.status_code == status, answer.text
        assert answer.json()["code"] == "unknown_mention"

        # Ana wrote on both when she saw all: she is told of the answer on what she still sees.
        g, scope_of_ana = w.shop.grid, w.scopes["ana"]
        plan = await Plan.new(g)
        path = f"/plan-versions/{plan.id}/comments"

        async def write(user: str, **body: Any) -> str:  # noqa: ANN401
            made = await w.ask("POST", path, user, json={"text": "Look", **body})
            assert made.status_code == 201, made.text
            id_: str = made.json()["id"]
            return id_

        assert (await change_scope(g.api, g.acme, "DELETE", scope_of_ana)).status_code == 204
        threads = [await write("ana", cell={"scope": levels(*scope)}) for scope in (MINE, THEIRS)]
        assert (await change_scope(g.api, g.acme, "PUT", scope_of_ana, ANA)).status_code == 200
        inside_, _ = [await write("user-1", reply_to=thread) for thread in threads]
        people = People(plan)
        await people.deliver()
        assert await people.told() == {("ana", "comment_reply", inside_)}

    world(scenario)


@pytest.mark.integration
@pytest.mark.slow
def test_a_limited_member_changes_what_is_inside(world: Run) -> None:
    async def scenario(w: World) -> None:
        plan = await Plan.new(w.shop.grid)
        path = f"/plan-versions/{plan.id}"
        edit = {**SCALE, **WHY, "base_seq": 0, "scope": levels(*MINE)}
        made = await w.ask("POST", f"{path}/adjustments", json=edit)
        assert made.status_code == 202, made.text
        await plan.apply()
        undone = await w.ask("POST", f"{path}/adjustments/{made.json()['id']}:undo", json=WHY)
        assert undone.status_code == 202, undone.text
        await plan.apply()
        locked = await w.ask("POST", f"{path}/locks", json={**WHY, "base_seq": 2, "scope": levels(*MINE)})
        assert locked.status_code == 202, locked.text
        await plan.apply()
        assert (await w.ask("POST", f"{path}/locks/{locked.json()['id']}:unlock", json=WHY)).status_code == 202
        said = await w.ask("POST", f"{path}/comments", json={"text": "Mine", "cell": {"scope": levels(*MINE)}})
        assert said.status_code == 201, said.text
        assert (await w.ask("DELETE", f"{path}/comments/{said.json()['id']}")).status_code == 204

        policy = {"item_code": "I0", "location_code": "L0", "review_days": 5}
        assert (await w.ask("PUT", "/inventory/policies", json={"policies": [policy]})).json() == {"changed": 1}
        seen = {"recommendations": [{"id": w.kept["my_proposed"]["id"], "revision": 1}]}
        accepted = await w.ask("POST", "/recommendations:accept", json=seen)
        assert accepted.status_code == 200, accepted.text
        released = await w.ask("POST", "/purchase-releases", json={})  # all accepted ones, of her part
        assert released.status_code == 201, released.text
        assert (released.json()["lines"], released.json()["left"]) == (2, 0)
        assert [one["item_code"] for one in await w.shop.listed("accepted")] == ["I7"]

    world(scenario)


@pytest.mark.integration
@pytest.mark.slow
def test_a_node_the_version_does_not_have_shows_nothing(world: Run) -> None:
    async def scenario(w: World) -> None:
        g = w.shop.grid
        cleo = await member(g.acme, "cleo", *PLANNERS)
        gone = {"limits": levels(("product", 3, ["NO-SUCH-NODE"]))}
        assert (await change_scope(g.api, g.acme, "PUT", cleo, gone)).status_code == 200
        grid = await w.ask("POST", f"{VERSION}/grid:query", "cleo", json=of_rows())
        assert (grid.status_code, grid.json()["rows"]) == (200, [])
        for path in (f"{RUN}/series", "/recommendations", "/inventory/policies", f"{VERSION}/adjustments"):
            answer = await w.ask("GET", path, "cleo")
            assert (answer.status_code, answer.json()["items"]) == (200, []), path

    world(scenario)


@pytest.mark.integration
@pytest.mark.slow
def test_a_new_hierarchy_is_loaded_before_anything_is_answered(world: Run) -> None:
    """The last of the file: it changes the newest hierarchy."""

    async def scenario(w: World) -> None:
        g = w.shop.grid
        moved = tree("product")
        for leaf in moved["leaves"]:
            if leaf["member_code"] == "I0":
                leaf["node_code"] = "PR2-3"  # out of PR3-0
        made = await g.ask("POST", "/hierarchies/product/versions", PLANNING_ADMIN, json={**moved, "base_version": 1})
        assert made.status_code == 201, made.text
        waiting = await w.ask("GET", f"{RUN}/series", params=ALL)
        refused(waiting, 503, "data_scope_not_ready")
        assert int(waiting.headers["Retry-After"]) > 0

        async def items() -> dict[str, Any]:
            found: dict[str, Any] = (await w.ask("GET", f"{RUN}/series", params=ALL)).json()
            return found

        async with g.worker():
            shown = await until(items, lambda one: "items" in one)
        assert {one["item_code"] for one in shown["items"]} == {"I1", "I2", "I3"}
        # A plan keeps the hierarchies that it was made with.
        grid = await w.ask("POST", f"{VERSION}/grid:query", json=of_rows())
        assert {row["code"] for row in grid.json()["rows"]} == {"I0", "I1", "I2", "I3"}

    world(scenario)
