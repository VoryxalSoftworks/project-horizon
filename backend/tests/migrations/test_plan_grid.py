"""The planning grid (issue #414), through the API and from ClickHouse: a plan version on a run whose forecast is
written by hand, so every sum is known, with four hierarchies of 8 levels. Run `make up` first, then
`pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import date, timedelta
from itertools import product as every
from typing import Any

import asyncpg
import httpx
import pyarrow as pa
import pytest
from local_database import connect_as
from temporalio.worker import Worker
from test_backtest_runs import history
from test_clickhouse_projections import Serving, serving
from test_demand_snapshots import committed
from test_forecast_runs import ACTOR, AS_OF, HORIZON, manifest
from test_ingestion import grants, new_tenant, runtime
from test_upload_routes import Api, HeaderIdentity

from horizon.core import lake
from horizon.core.canonical.contracts import DEMAND_TYPES
from horizon.core.clickhouse import ClickHouse, provision_tenant
from horizon.core.clickhouse_loads import ProjectionMismatch
from horizon.core.db_roles import ADMIN, WORKER
from horizon.core.permissions import PLANNING_ADMIN, VIEWER
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.settings import load_settings
from horizon.core.temporal import connect
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.projection_queue import PROJECTION_TASK_QUEUE
from horizon.core.workflows.runs import GrantRuns
from horizon.entrypoints.api import create_app
from horizon.modules.forecasting import api as forecasting
from horizon.modules.forecasting.application import runs
from horizon.modules.forecasting.application.forecast import forecast_schema
from horizon.modules.planning import api as planning
from horizon.modules.planning.application.grid_load import load_grid, load_history
from horizon.modules.planning.domain.demand_types import DemandType

pytestmark = [pytest.mark.integration, pytest.mark.slow]

LEVELS = 8
KEYS = {"product": "item_code", "location": "location_code", "customer": "customer_code", "channel": "channel_code"}
DATASETS = {"product": "items", "location": "locations", "customer": "customers", "channel": "channels"}
MEMBERS = {
    "product": [f"I{n}" for n in range(8)],
    "location": ["L0", "L1", "L2"],
    "customer": ["C0", "C1"],
    "channel": ["H0", "H1"],
}
TYPES = ("order", "shipment")
UNPLACED = "I-NEW"  # an item of the forecast that the hierarchy does not have
FIRST = AS_OF
WEEKS = [FIRST + timedelta(weeks=n) for n in range(HORIZON)]


def node(hierarchy: str, member: str, level: int) -> str | None:
    """The member's node at the level: neighbours meet two by two on the way up."""
    if member not in MEMBERS[hierarchy]:
        return None if level > 1 else member
    place = MEMBERS[hierarchy].index(member)
    return member if level == 1 else f"{hierarchy[:2].upper()}{level}-{place >> (level - 1)}"


def tree(hierarchy: str) -> dict[str, Any]:
    nodes = {}
    for member in MEMBERS[hierarchy]:
        for level in range(2, LEVELS + 1):
            code = node(hierarchy, member, level)
            parent = {"parent_code": node(hierarchy, member, level + 1)} if level < LEVELS else {}
            nodes[code] = {"node_code": code, "name": f"Name of {code}", "level": level, **parent}
    return {
        "base_version": 0,
        "levels": [{"level": level, "name": f"Level {level}"} for level in range(1, LEVELS + 1)],
        "nodes": list(nodes.values()),
        "leaves": [{"member_code": member, "node_code": node(hierarchy, member, 2)} for member in MEMBERS[hierarchy]],
    }


def series() -> list[dict[str, str]]:
    combinations = every(
        [*MEMBERS["product"], UNPLACED], *(MEMBERS[name] for name in ("location", "customer", "channel"))
    )
    # Not every combination sells.
    return [dict(zip(KEYS, one, strict=True)) for place, one in enumerate(combinations) if place % 5]


def forecast_rows(demand_types: Sequence[str | None] = (None,)) -> list[dict[str, Any]]:
    """The series above, once for each type: those of the second are 1,000 more, and so on."""
    rows = []
    for (kind, demand_type), (place, keys) in every(enumerate(demand_types), enumerate(series())):
        for lag, start in enumerate(WEEKS, start=1):
            point = float(kind * 1000 + place * 10 + lag)
            codes = {**{KEYS[name]: code for name, code in keys.items()}, "demand_type": demand_type}
            quantiles = {"p10": point / 2, "p50": point, "p90": point * 2}
            rows.append({**codes, "model": "ets", "lag": lag, "period_start": start, "forecast": point, **quantiles})
    return rows


@dataclass
class Grid:
    api: Api
    acme: TenantContext
    work: UnitOfWork  # the worker's
    storage: ObjectStorage
    serving: Serving
    snapshot_id: uuid.UUID
    other: TenantContext
    worker: Callable[..., Worker]  # one that loads grids, not started
    admin: asyncpg.Connection
    version: str = ""
    without_errors: str = ""  # for the tests of the ranges, whose `version` has errors
    rows: list[dict[str, Any]] = field(default_factory=list)
    temporal: Any = None  # the client of `worker`

    async def ask(self, method: str, path: str, *roles: str, **options: Any) -> httpx.Response:  # noqa: ANN401
        tenant = options.pop("tenant", self.acme)
        headers = self.api.caller(tenant, roles or (VIEWER,))
        return await self.api.http.request(method, f"/v1{path}", headers=headers, **options)

    async def run(self, errors: pa.Table | None = None, demand_types: Sequence[str | None] = (None,)) -> uuid.UUID:
        """A published run with the forecast above, in parts of 7 rows, so that parts cut series. With `errors`, the run
        keeps them and its projections are loaded."""
        run_id = uuid.uuid4()
        plan = manifest(self.snapshot_id, as_of=AS_OF)
        await runs.register_run(self.work, self.acme, run_id, plan, code_version="test", actor=ACTOR)
        rows = forecast_rows(demand_types)
        if demand_types == (None,):
            self.rows = rows
        table = pa.Table.from_pylist(rows, schema=forecast_schema((0.1, 0.5, 0.9)))
        written = lake.TenantLake(self.storage, self.acme)
        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(lake, "PART_ROWS", 7 * 25)
            await written.write_table(written.layout.forecast_run_table(run_id, "forecast"), table)
            if errors is not None:
                await written.write_table(written.layout.forecast_run_table(run_id, "forecast_errors"), errors)
        await runs.complete_run(self.work, self.acme, run_id, "0" * 64, actor=ACTOR)
        if errors is not None:
            s = self.serving
            await forecasting.project_run(self.work, self.storage, s.clickhouse, s.identities, self.acme, run_id)
        assert await runs.publish_run(self.work, self.acme, run_id, actor=ACTOR)
        return run_id

    async def plan(self, run_id: uuid.UUID) -> str:
        made = await self.ask(
            "POST", "/plan-versions", "demand-planner", json={"run_id": str(run_id), "name": "January"}
        )
        assert made.status_code == 201, made.text
        found: str = made.json()["id"]
        return found

    async def load(self, version: str) -> None:
        s = self.serving
        of = (self.work, self.storage, s.clickhouse, s.identities, self.acme, uuid.UUID(version))
        await load_grid(*of, load_run=forecasting.load_grid_series)
        await load_history(*of, load=forecasting.load_grid_history)

    async def query(self, rows: list[tuple[str, int]], version: str = "", **body: Any) -> httpx.Response:  # noqa: ANN401
        levels = [{"hierarchy": name, "level": level} for name, level in rows]
        return await self.ask(
            "POST", f"/plan-versions/{version or self.version}/grid:query", json={"rows": levels, "limit": 200, **body}
        )

    def expected(
        self, hierarchy: str, level: int, keep: Callable[[dict[str, Any]], bool] = lambda _: True
    ) -> dict[str | None, list[float]]:
        """The sums by node, made here."""
        sums: dict[str | None, list[float]] = defaultdict(lambda: [0.0] * HORIZON)
        for row in filter(keep, self.rows):
            sums[node(hierarchy, row[KEYS[hierarchy]], level)][row["lag"] - 1] += row["forecast"]
        return dict(sums)


def shown(answer: httpx.Response) -> dict[str | None, list[float]]:
    assert answer.status_code == 200, answer.text
    return {row["code"]: row["values"] for row in answer.json()["rows"]}


def at(hierarchy: str, level: int, *codes: str) -> Callable[[dict[str, Any]], bool]:
    return lambda row: node(hierarchy, row[KEYS[hierarchy]], level) in codes


async def build(stack: Any, opened: AsyncExitStack[Any]) -> Grid:  # noqa: ANN401 - conftest's FileStack
    acme = await new_tenant(stack.tenants, "acme")
    snapshot = await committed(acme, history())
    s = await opened.enter_async_context(serving())
    await provision_tenant(s.clickhouse, s.admin, s.identities, acme.tenant_id)
    work, storage = await opened.enter_async_context(runtime(WORKER))
    app = create_app(load_settings())
    app.add_middleware(HeaderIdentity)
    await opened.enter_async_context(app.router.lifespan_context(app))
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api")
    await opened.enter_async_context(http)
    other = await new_tenant(stack.tenants, "other")
    client, interceptor = await connect(load_settings()), TenantGrantInterceptor(grants(), GrantRuns.in_postgres(work))
    admin = await connect_as(ADMIN, stack.database)
    opened.push_async_callback(admin.close)

    async def snapshot_of_run(unit_of_work: UnitOfWork, context: TenantContext, run_id: uuid.UUID) -> uuid.UUID:
        return (await forecasting.get_run(unit_of_work, context, run_id)).snapshot_id

    def worker(load_run: Any = forecasting.load_grid_series) -> Worker:  # noqa: ANN401
        activities = planning.GridActivities(
            work, storage, s.clickhouse, s.identities, load_run, forecasting.load_grid_history, snapshot_of_run
        )
        return Worker(
            client,
            task_queue=PROJECTION_TASK_QUEUE,
            workflows=list(planning.GRID_WORKFLOWS),
            activities=[
                activities.load,
                activities.load_hierarchy,
                activities.apply_edits,
                activities.freeze,
                activities.measure,
            ],
            interceptors=[interceptor],
        )

    grid = Grid(Api(http, app), acme, work, storage, s, snapshot.id, other, worker, admin)
    more = {
        "items": {"uom": "UN", "description": "Item"},
        "locations": {"name": "Place", "location_type": "store"},
        "customers": {"name": "Customer"},
        "channels": {"name": "Channel"},
    }
    for hierarchy, dataset in DATASETS.items():
        for member in MEMBERS[hierarchy]:
            body = {KEYS[hierarchy]: member, **more[dataset]}
            assert (await grid.ask("POST", f"/{dataset}", PLANNING_ADMIN, json=body)).status_code == 201
        made = await grid.ask("POST", f"/hierarchies/{hierarchy}/versions", PLANNING_ADMIN, json=tree(hierarchy))
        assert made.status_code == 201, made.text
    grid.temporal = client
    grid.version = await grid.plan(await grid.run())
    await grid.load(grid.version)
    return grid


@pytest.fixture(scope="module")
def grid(file_stack: Any) -> Iterator[Callable[[Callable[[Grid], Awaitable[None]]], None]]:  # noqa: ANN401
    """Runs a scenario on the plan version above, built once for the file."""
    with asyncio.Runner() as runner:
        opened = AsyncExitStack[Any]()
        try:
            made = runner.run(build(file_stack, opened))
            yield lambda scenario: runner.run(scenario(made))  # type: ignore[arg-type]
        finally:
            runner.run(opened.aclose())


Run = Callable[[Callable[[Grid], Awaitable[None]]], None]


def test_every_level_sums_to_the_series_below_it(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        total = [sum(row["forecast"] for row in g.rows if row["lag"] == lag) for lag in range(1, HORIZON + 1)]
        for hierarchy, level in every(KEYS, range(1, LEVELS + 1)):
            answer = await g.query([(hierarchy, level)])
            assert shown(answer) == g.expected(hierarchy, level), (hierarchy, level)
            body = answer.json()
            assert body["periods"] == [week.isoformat() for week in WEEKS]
            assert [sum(column) for column in zip(*shown(answer).values(), strict=True)] == total
            assert sum(row["series"] for row in body["rows"]) == len(series())

    grid(scenario)


def test_series_outside_a_hierarchy_are_counted(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        answer = (await g.query([("product", 8)])).json()
        assert [(row["code"], row["name"]) for row in answer["rows"]] == [("PR8-0", "Name of PR8-0"), (None, None)]
        inside = await g.query([("product", 8), ("product", 1)], parents=[None])
        assert shown(inside) == g.expected("product", 1, at("product", 1, UNPLACED))
        members = (await g.query([("product", 1)])).json()["rows"]
        assert {row["code"]: row["name"] for row in members} == dict.fromkeys(MEMBERS["product"], "Item") | {
            UNPLACED: None
        }

    grid(scenario)


def test_rows_nest_across_the_four_hierarchies(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        rows = [("product", 3), ("location", 2), ("product", 2), ("customer", 1), ("channel", 1)]
        opened: list[str] = []
        keep = [lambda _: True]
        for place, (hierarchy, level) in enumerate(rows):
            answer = await g.query(rows, parents=opened)
            expected = g.expected(hierarchy, level, lambda row: all(one(row) for one in keep))  # noqa: B023
            assert shown(answer) == expected and expected, place
            code = answer.json()["rows"][0]["code"]
            opened.append(code)
            keep.append(at(hierarchy, level, code))

    grid(scenario)


def test_filters_of_the_four_hierarchies_meet(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        wanted = [("product", 2, ["PR2-0", "PR2-1"]), ("location", 1, ["L0", "L2"]), ("customer", 2, ["CU2-0"])]
        wanted.append(("channel", 1, ["H1"]))
        filters = [{"hierarchy": name, "level": level, "codes": codes} for name, level, codes in wanted]
        answer = await g.query([("product", 1)], filters=filters)
        keep = [at(name, level, *codes) for name, level, codes in wanted]
        expected = g.expected("product", 1, lambda row: all(one(row) for one in keep))
        assert shown(answer) == expected and len(expected) == 4
        nothing = await g.query([("product", 1)], filters=[{"hierarchy": "product", "level": 3, "codes": ["NO"]}])
        assert nothing.json()["rows"] == [] and len(nothing.json()["periods"]) == HORIZON

        pages, cursor = [], None
        while True:
            page = (await g.query([("product", 1)], limit=4, cursor=cursor)).json()
            pages.append([row["code"] for row in page["rows"]])
            cursor = page["next_cursor"]
            if cursor is None:
                break
        assert [code for page in pages for code in page] == sorted([*MEMBERS["product"], UNPLACED])
        last = (await g.query([("product", 2)], limit=4)).json()
        after = (await g.query([("product", 2)], limit=4, cursor=last["next_cursor"])).json()
        assert [row["code"] for row in after["rows"]] == [None] and after["next_cursor"] is None
        other = await g.query([("product", 1)], limit=4, cursor=last["next_cursor"])
        assert (other.status_code, other.json()["code"]) == (400, "invalid_cursor")

    grid(scenario)


def test_weeks_become_months_and_quarters(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        weeks = g.expected("product", 8)
        for bucket, start in (
            ("month", lambda day: day.replace(day=1)),
            ("quarter", lambda day: date(day.year, (day.month - 1) // 3 * 3 + 1, 1)),
        ):
            answer = await g.query([("product", 8)], bucket=bucket)
            starts = sorted({start(week) for week in WEEKS})
            assert answer.json()["periods"] == [day.isoformat() for day in starts]
            assert shown(answer) == {
                code: [sum(v for v, week in zip(values, WEEKS, strict=True) if start(week) == day) for day in starts]
                for code, values in weeks.items()
            }
        window = await g.query([("product", 8)], first=WEEKS[1].isoformat(), last=WEEKS[2].isoformat())
        assert shown(window) == {code: values[1:3] for code, values in weeks.items()}

        for body in (
            {"rows": [("product", 2)], "bucket": "day"},  # the forecast is by week
            {"rows": [("product", 2), ("product", 2)]},
            {"rows": [("product", 2), ("product", 3)]},
            {"rows": [("product", 2)], "parents": ["PR2-0"]},
        ):
            refused = await g.query(**body)
            assert (refused.status_code, refused.json()["code"]) == (422, "invalid_grid_query"), body

    grid(scenario)


def test_the_answer_has_points_only(grid: Run) -> None:
    """The run has quantiles; their sum is no quantile, so the grid never shows one."""

    async def scenario(g: Grid) -> None:
        body = (await g.query([("product", 8)])).json()
        assert body["measure"] == "statistical"
        assert all(set(row) == {"code", "name", "series", "values", "consensus"} for row in body["rows"])

    grid(scenario)


def test_a_query_reads_one_row_per_series(grid: Run) -> None:
    """The time is not judged in CI. What it follows from is: a query reads the series, not series × periods, and the
    members of the hierarchies it names."""

    async def scenario(g: Grid) -> None:
        s = g.serving
        filters = [{"hierarchy": "location", "level": 2, "codes": ["LO2-0"]}]
        await g.query([("product", 5)], filters=filters)
        await s.clickhouse.execute(s.admin, "SYSTEM FLUSH LOGS query_log")
        (last,) = await s.clickhouse.query(
            s.admin,
            "SELECT read_rows FROM system.query_log WHERE type = 'QueryFinish' AND current_database = {db:String} "
            "AND query LIKE '%arraySlice(sumForEach(forecast)%' AND query NOT LIKE '%query_log%' "
            "ORDER BY event_time_microseconds DESC LIMIT 1",
            {"db": s.clickhouse.database},
        )
        rows = await s.count(g.acme.tenant_id, "SELECT count() AS n FROM forecast_series_by_code")
        members = len(MEMBERS["product"]) + len(MEMBERS["location"])
        assert int(str(last["read_rows"])) <= rows + 2 * members
        assert len(series()) <= rows < len(series()) + 10  # a few cut by the end of a part

    grid(scenario)


def test_a_plan_keeps_the_tree_it_was_made_with(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        before = (await g.query([("location", 2)])).json()
        moved = tree("location")
        moved["base_version"] = 1
        moved["leaves"] = [{"member_code": member, "node_code": "LO2-1"} for member in MEMBERS["location"]]
        made = await g.ask("POST", "/hierarchies/location/versions", PLANNING_ADMIN, json=moved)
        assert made.status_code == 201, made.text
        version = (await g.ask("GET", f"/plan-versions/{g.version}")).json()

        newer = await g.plan(version["run_id"])
        await g.load(newer)

        assert (await g.query([("location", 2)])).json() == before
        assert set(shown(await g.query([("location", 2)], newer))) == {"LO2-1"}

    grid(scenario)


def test_a_repeated_load_adds_nothing(grid: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario(g: Grid) -> None:
        async def held() -> list[int]:
            tables = ("forecast_series_by_code", "hierarchy_members")
            return [await g.serving.count(g.acme.tenant_id, f"SELECT count() AS n FROM {name}") for name in tables]  # noqa: S608

        before = await held()
        # As after a worker that stopped between the load and its record.
        await g.admin.execute("DELETE FROM planning.grid_loads")
        await g.load(g.version)
        assert await held() == before

        # As two loads at once: neither sees what the other sends, and ClickHouse keeps one of each insert.
        await g.admin.execute("DELETE FROM planning.grid_loads")
        real, forgotten = ClickHouse.query, set[str]()

        async def forgetful(self: ClickHouse, who: Any, sql: str, params: Any = None) -> Any:  # noqa: ANN401
            counts = "sum(cells)" in sql or "count() AS n FROM hierarchy_members" in sql
            if counts and f"{sql}{params}" not in forgotten:
                forgotten.add(f"{sql}{params}")
                return [] if "sum(cells)" in sql else [{"n": "0"}]
            return await real(self, who, sql, params)

        monkeypatch.setattr(ClickHouse, "query", forgetful)
        await g.load(g.version)
        monkeypatch.setattr(ClickHouse, "query", real)
        assert len(forgotten) == 5 and await held() == before
        assert shown(await g.query([("product", 8)])) == g.expected("product", 8)

    grid(scenario)


def test_a_load_that_fails_for_good_is_not_started_by_every_query(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        async def broken(*_: object) -> None:
            raise ProjectionMismatch("the rows differ")

        version = await g.plan(await g.run())
        async with g.worker(broken), asyncio.timeout(60):
            while (answer := await g.query([("product", 8)], version)).json()["code"] == "grid_not_ready":
                await asyncio.sleep(1)
        assert (answer.status_code, answer.json()["code"]) == (409, "grid_load_failed")
        assert 600 < int(answer.headers["retry-after"]) <= 900

        await g.admin.execute("UPDATE planning.grid_load_failures SET failed_at = now() - interval '16 minutes'")
        async with g.worker(), asyncio.timeout(60):
            while (answer := await g.query([("product", 8)], version)).status_code == 409:
                assert answer.json()["code"] == "grid_not_ready"
                await asyncio.sleep(1)
        assert shown(answer) == g.expected("product", 8)

    grid(scenario)


def test_a_missing_load_is_started_and_the_grid_answers_after_it(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        version = await g.plan(await g.run())  # nobody serves the queue yet, so its load waits
        waiting = await g.query([("product", 8)], version)
        assert (waiting.status_code, waiting.json()["code"]) == (409, "grid_not_ready")
        assert int(waiting.headers["retry-after"]) >= 1
        body = {"rows": [{"hierarchy": "product", "level": 1}]}
        hidden = await g.ask("POST", f"/plan-versions/{version}/grid:query", json=body, tenant=g.other)
        assert (hidden.status_code, hidden.json()["code"]) == (404, "plan_version_not_found")

        async with g.worker():
            async with asyncio.timeout(60):
                while (answer := await g.query([("product", 8)], version)).status_code == 409:
                    await asyncio.sleep(1)
        assert shown(answer) == g.expected("product", 8)

    grid(scenario)


def of_type(demand_type: str) -> dict[str, Any]:
    """The part of `forecast_rows(TYPES)` that is of the type, by node: the members and the top of each hierarchy."""
    rows = [row for row in forecast_rows(TYPES) if row["demand_type"] == demand_type]
    found: dict[str, Any] = {}
    for hierarchy, level in every(KEYS, (1, LEVELS)):
        sums: dict[str | None, list[float]] = defaultdict(lambda: [0.0] * HORIZON)
        for row in rows:
            sums[node(hierarchy, row[KEYS[hierarchy]], level)][row["lag"] - 1] += row["forecast"]
        found[f"{hierarchy}.{level}"] = dict(sums)
    return found


def test_a_number_is_of_one_demand_type(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        version = await g.plan(await g.run(demand_types=TYPES))
        await g.load(version)
        for demand_type in TYPES:
            expected = of_type(demand_type)
            for hierarchy, level in every(KEYS, (1, LEVELS)):
                answer = await g.query([(hierarchy, level)], version, demand_type=demand_type)
                assert shown(answer) == expected[f"{hierarchy}.{level}"], (demand_type, hierarchy, level)
                assert answer.json()["demand_type"] == demand_type
                assert sum(row["series"] for row in answer.json()["rows"]) == len(series())
        page = (await g.query([("product", 1)], version, demand_type="order", limit=2)).json()
        body = {"limit": 2, "cursor": page["next_cursor"]}
        after = await g.query([("product", 1)], version, demand_type="order", **body)
        assert len(shown(after)) == 2 and not set(shown(after)) & {row["code"] for row in page["rows"]}
        other = await g.query([("product", 1)], version, demand_type="shipment", **body)
        assert (other.status_code, other.json()["code"]) == (400, "invalid_cursor")

    grid(scenario)


def test_several_types_must_be_told_apart(grid: Run) -> None:
    assert tuple(DemandType) == DEMAND_TYPES  # those a tenant's file may have

    async def scenario(g: Grid) -> None:
        version = await g.plan(await g.run(demand_types=TYPES))
        assert (await g.ask("GET", f"/plan-versions/{version}")).json()["demand_types"] is None  # not loaded yet
        await g.load(version)
        assert (await g.ask("GET", f"/plan-versions/{version}")).json()["demand_types"] == list(TYPES)

        unnamed = await g.query([("product", 8)], version)
        assert (unnamed.status_code, unnamed.json()["code"]) == (422, "demand_type_required")
        assert "order, shipment" in unnamed.json()["detail"]
        absent = await g.query([("product", 8)], version, demand_type="invoice")
        assert (absent.status_code, absent.json()["code"]) == (422, "invalid_grid_query")
        unknown = await g.query([("product", 8)], version, demand_type="sales")
        assert (unknown.status_code, unknown.json()["code"]) == (422, "validation_failed")

    grid(scenario)


def test_a_run_of_one_type_or_none_needs_no_name(grid: Run) -> None:
    async def scenario(g: Grid) -> None:
        one = await g.plan(await g.run(demand_types=("shipment",)))
        await g.load(one)
        for named in ({}, {"demand_type": "shipment"}):
            answer = await g.query([("product", 8)], one, **named)
            assert shown(answer) == g.expected("product", 8)
            assert answer.json()["demand_type"] == "shipment"
        assert (await g.ask("GET", f"/plan-versions/{one}")).json()["demand_types"] == ["shipment"]

        none = await g.query([("product", 8)])
        assert none.json()["demand_type"] is None
        assert (await g.ask("GET", f"/plan-versions/{g.version}")).json()["demand_types"] == []
        refused = await g.query([("product", 8)], demand_type="order")
        assert (refused.status_code, refused.json()["code"]) == (422, "invalid_grid_query")

    grid(scenario)


def test_a_run_loaded_before_the_types_is_loaded_again_once(grid: Run) -> None:
    """By the workflow, which a query starts again for a plan version whose load ended well long ago."""

    async def scenario(g: Grid) -> None:
        async def prepared(version: str) -> httpx.Response:
            async with asyncio.timeout(60):
                while (answer := await g.query([("product", 8)], version)).status_code == 409:
                    await asyncio.sleep(1)
            return answer

        version = await g.plan(await g.run(demand_types=TYPES))
        async with g.worker():
            await prepared(version)
            count = "SELECT count() AS n FROM forecast_series_by_code"
            before = await g.serving.count(g.acme.tenant_id, count)
            await g.admin.execute("UPDATE planning.grid_loads SET demand_types = NULL")
            waiting = await g.query([("product", 8)], version)
            assert (waiting.status_code, waiting.json()["code"]) == (409, "grid_not_ready")
            unnamed = await prepared(version)
        assert (unnamed.status_code, unnamed.json()["code"]) == (422, "demand_type_required")
        assert (await g.ask("GET", f"/plan-versions/{version}")).json()["demand_types"] == list(TYPES)
        orders = await g.query([("product", 8)], version, demand_type="order")
        assert shown(orders) == of_type("order")["product.8"]
        assert await g.serving.count(g.acme.tenant_id, count) == before

    grid(scenario)
