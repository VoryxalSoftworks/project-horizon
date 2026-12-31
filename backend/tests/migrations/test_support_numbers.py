"""The numbers of forecasts and plans as support reads them through the console (issue #596, ADR-0034), next to those
the customer sees, on a throwaway PostgreSQL and ClickHouse. What the stores refuse by themselves is in
test_support_numbers_isolation.py.

Run `make up` first, then `pytest -m integration`."""

# ci: about 140 s

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Iterator
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, cast
from uuid import UUID

import httpx
import pytest
from console_support import ADMIN_ID, console, work_as
from local_database import connect_as
from support_attacks import TENANT_ADMIN, approve, as_api, attacker
from temporalio.worker import Worker
from test_forecast_runs import HORIZON
from test_ingestion import grants
from test_plan_adjustments import Plan
from test_plan_grid import KEYS, Grid, build, series
from test_run_reads import Review, reviewing

from horizon.core.clickhouse import ClickHouse, Row, admin_credentials
from horizon.core.clickhouse_support import ensure_support_users
from horizon.core.database import create_database_engine
from horizon.core.db_roles import ADMIN, API
from horizon.core.schedules import run_due
from horizon.core.settings import load_settings
from horizon.core.temporal import connect as connect_temporal
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.runs import GrantRuns
from horizon.entrypoints.scheduler import WHILE_CLOSED, starters
from horizon.entrypoints.worker import REGISTRY
from horizon.modules.billing import api as billing
from horizon.modules.planning.domain import edits as rules
from horizon.modules.tenancy import api as tenancy
from horizon.modules.tenancy.application.support_keys import copy_key_hashes
from horizon.modules.tenancy.domain.support_access import LIST_VERSION
from horizon_console import support_numbers, support_reads

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

ENDED = "UPDATE tenancy.support_accesses SET ended_by_user = $2 WHERE id = $1"


@dataclass
class Support:
    """A platform admin at the console, with an open access of the tenant."""

    http: httpx.AsyncClient
    tenant: UUID
    database: str
    access: UUID

    @property
    def path(self) -> str:
        return f"/tenants/{self.tenant}/support-accesses/{self.access}"

    @property
    def state(self) -> Any:  # noqa: ANN401 - Starlette's
        return cast(Any, self.http._transport).app.state

    async def ask(self, method: str, path: str, **options: Any) -> httpx.Response:  # noqa: ANN401
        return await self.http.request(method, f"{self.path}/{path}", **options)

    async def find(self, run_id: UUID, **codes: str) -> dict[str, Any]:
        found = await self.ask("POST", f"forecast-runs/{run_id}/series:find", json=codes)
        assert found.status_code == 200, found.text
        return cast("dict[str, Any]", found.json())

    async def rows(self, version: str, **asked: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        """Every row of the plan, page after page."""
        rows: list[dict[str, Any]] = []
        cursor = None
        while True:
            answer = await self.ask("POST", f"plan-versions/{version}/numbers:query", json=asked | {"cursor": cursor})
            assert answer.status_code == 200, answer.text
            assert answer.headers["cache-control"] == "no-store"
            page = answer.json()
            assert len(page["items"]) <= asked.get("limit", 50) and len(page["periods"]) == HORIZON
            rows += page["items"]
            cursor = page["next_cursor"]
            if cursor is None:
                return rows

    async def fetch(self, sql: str, *args: object) -> list[Any]:
        connection = await connect_as(ADMIN, self.database)
        try:
            return list(await connection.fetch(sql, *args))
        finally:
            await connection.close()

    async def reads(self) -> list[dict[str, Any]]:
        """The reads in the tenant's log, as they are committed now."""
        rows = await self.fetch(
            "SELECT details ->> 'view' AS view, details ->> 'item' AS item, details ->> 'series' AS series "
            "FROM audit.events WHERE action = 'support_access.read' AND target_id = $1 ORDER BY occurred_at",
            str(self.access),
        )
        return [{key: value for key, value in row.items() if value is not None} for row in rows]


async def made_ready(database: str) -> None:
    """The two ClickHouse users, as the migration job makes them."""
    settings = load_settings(local_database_role=ADMIN)
    clickhouse, admin, engine = ClickHouse.from_settings(settings), admin_credentials(settings), None
    assert clickhouse is not None and admin is not None and settings.pg_database == database
    try:
        engine = create_database_engine(settings)
        await ensure_support_users(clickhouse, admin, engine)
    finally:
        await clickhouse.aclose()
        if engine is not None:
            await engine.dispose()


async def allowed(tenant: TenantContext, database: str, list_version: int = LIST_VERSION) -> UUID:
    async with attacker(connect_as, database, tenant.tenant_id) as asking:
        access = await asking.ask(ADMIN_ID)
    await approve(connect_as, database, tenant.tenant_id, access, list_version)
    return access


async def opened(http: httpx.AsyncClient, tenant: TenantContext, database: str, work: Any, store: Any) -> Support:  # noqa: ANN401
    """An approved access whose hashes were copied, as the worker's activity does."""
    access = await allowed(tenant, database)
    assert await copy_key_hashes(work, store, tenant, access) > 1000
    return Support(http, tenant.tenant_id, database, access)


def refused(answer: httpx.Response, code: str, status: int = 409) -> None:
    assert (answer.status_code, answer.json().get("code")) == (status, code), answer.text
    assert "items" not in answer.json() and "forecast" not in answer.json()


# ---- one series of a run ------------------------------------------------------------------------------------ #


def with_run(
    tenants: list[TenantContext], database: str, scenario: Callable[[Review, Support, UUID], Awaitable[None]]
) -> None:
    async def main(r: Review) -> None:
        run_id = await r.run()
        await made_ready(database)
        async with console() as http:
            await scenario(r, await opened(http, r.acme, database, r.work, r.serving.clickhouse), run_id)

    reviewing(tenants, main)


def test_a_series_shows_history_forecast_and_range(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(r: Review, support: Support, run_id: UUID) -> None:
        for item in ("A", "B", "C"):
            found = await support.find(run_id, item_code=item)
            assert found["loaded_at"] is not None and found["pruned_at"] is None and found["keys"] == ["item_code"]
            series_id = found["series_id"]
            answer = await support.ask("GET", f"forecast-runs/{run_id}/series/{series_id}")
            assert answer.status_code == 200, answer.text
            assert answer.headers["cache-control"] == "no-store"
            seen, theirs = answer.json(), (await r.get(f"/forecast-runs/{run_id}/series/{series_id}")).json()

            assert (seen["codes"]["item_code"], seen["codes"]["location_code"], seen["bucket"]) == (item, "", "week")
            assert (
                seen["model"]
                and [{key: one[key] for key in ("period_start", "forecast", "quantiles")} for one in theirs["forecast"]]
                == seen["forecast"]
            )
            assert all(one["quantiles"] for one in seen["forecast"])
            known = {one["period_start"]: one["value"] for one in theirs["history"] if one["value"] is not None}
            assert known == {
                one["period_start"]: one["quantity"] for one in seen["history"] if one["quantity"] is not None
            }
            assert seen["older_before"] is None
            # Every period from the first record on, one after the other.
            days = [date.fromisoformat(one["period_start"]) for one in seen["history"]]
            first = date.fromisoformat(seen["forecast"][0]["period_start"])
            assert days[-1] == first - timedelta(weeks=1) and days[0].isoformat() == min(known)
            assert {later - day for day, later in zip(days, days[1:], strict=False)} == {timedelta(weeks=1)}

        # The history a page at a time gives the same periods, each once.
        whole = (await support.ask("GET", f"forecast-runs/{run_id}/series/{series_id}")).json()["history"]
        monkeypatch.setattr(support_numbers, "HISTORY_PAGE", 4)
        page = (await support.ask("GET", f"forecast-runs/{run_id}/series/{series_id}")).json()
        pages = page["history"]
        while (before := page["older_before"]) is not None:
            asked = await support.ask("GET", f"forecast-runs/{run_id}/series/{series_id}", params={"before": before})
            page = asked.json()
            assert (page["forecast"], page["codes"], page["model"]) == ([], None, None)
            assert 0 < len(page["history"]) <= 4
            pages = page["history"] + pages
        assert pages == whole and len(pages) > 8

    with_run(tenants, migrated, scenario)


def test_what_is_not_there_is_said(migrated: str, clickhouse_database: str, tenants: list[TenantContext]) -> None:
    async def scenario(r: Review, support: Support, run_id: UUID) -> None:
        assert (await support.find(run_id, item_code="NO"))["series_id"] is None
        assert (await support.find(run_id, item_code="A", location_code="L1"))["series_id"] is None
        for series_id, status in (("12345", 404), (str(2**64), 404), ("abc", 422)):
            answer = await support.ask("GET", f"forecast-runs/{run_id}/series/{series_id}")
            assert answer.status_code == status, series_id
        nothing = uuid.uuid4()
        refused(await support.ask("GET", f"forecast-runs/{nothing}/series/1"), "support_item_not_found", 404)
        gone = await support.ask("POST", f"forecast-runs/{nothing}/series:find", json={"item_code": "A"})
        refused(gone, "support_item_not_found", 404)

        unloaded = await r.run(project=False)
        found = await support.find(unloaded, item_code="A")
        assert (found["loaded_at"], found["series_id"], found["keys"]) == (None, None, ["item_code"])
        refused(await support.ask("GET", f"forecast-runs/{unloaded}/series/1"), "support_numbers_not_loaded")
        # Its numbers were deleted after nothing used them.
        await support.fetch(
            "INSERT INTO forecasting.pruned_projections (tenant_id, run_id) VALUES ($1, $2)", support.tenant, run_id
        )
        found = await support.find(run_id, item_code="A")
        assert found["pruned_at"] is not None and found["series_id"] is None
        refused(await support.ask("GET", f"forecast-runs/{run_id}/series/1"), "support_numbers_not_loaded")

    with_run(tenants, migrated, scenario)


def test_each_read_is_in_the_log_before_it_happens(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(r: Review, support: Support, run_id: UUID) -> None:
        series_id = (await support.find(run_id, item_code="A"))["series_id"]
        store, asked = support.state.numbers, []
        real = store.query

        async def watched(*args: Any, **options: Any) -> list[Row]:  # noqa: ANN401
            asked.append(await support.reads())  # on a connection of its own: what is committed
            return cast("list[Row]", await real(*args, **options))

        monkeypatch.setattr(store, "query", watched)
        first = {"view": "run_numbers", "item": str(run_id)}
        assert await support.reads() == [first]  # and not the codes that were typed
        await support.ask("GET", f"forecast-runs/{run_id}/series/{series_id}")
        assert asked and all(log == [first, first | {"series": series_id}] for log in asked)

    with_run(tenants, migrated, scenario)


def test_a_read_that_cannot_be_recorded_reads_nothing(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(r: Review, support: Support, run_id: UUID) -> None:
        series_id = (await support.find(run_id, item_code="A"))["series_id"]
        path = f"forecast-runs/{run_id}/series/{series_id}"
        store = support.state.numbers
        real = store.query

        async def never(*_: Any, **__: Any) -> list[Row]:  # noqa: ANN401
            raise AssertionError("ClickHouse was asked")

        monkeypatch.setattr(store, "query", never)
        await support.fetch("REVOKE INSERT ON audit.events FROM console_rt")
        assert (await support.ask("GET", path)).status_code == 500
        await support.fetch("GRANT INSERT ON audit.events TO console_rt")

        # And when the code forgets the record, PostgreSQL gives no key.
        async def forgets(*_: object, **__: object) -> UUID:
            return uuid.uuid4()

        with monkeypatch.context() as patched:
            patched.setattr(support_reads.tenancy, "record_support_read", forgets)
            refused(await support.ask("GET", path), "support_access_wrong_state")
        monkeypatch.setattr(store, "query", real)
        assert (await support.ask("GET", path)).status_code == 200

    with_run(tenants, migrated, scenario)


def test_an_access_that_ends_during_a_read_shows_nothing(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(r: Review, support: Support, run_id: UUID) -> None:
        store = support.state.numbers
        real = store.query
        answers = []

        async def then_the_tenant_ends_it(*args: Any, **options: Any) -> list[Row]:  # noqa: ANN401
            rows = cast("list[Row]", await real(*args, **options))
            if not answers:  # after the first answer, whose key still opens
                await as_api(connect_as, migrated, support.tenant, ENDED, support.access, TENANT_ADMIN)
            answers.append(rows)
            return rows

        monkeypatch.setattr(store, "query", then_the_tenant_ends_it)
        ended = await support.ask("POST", f"forecast-runs/{run_id}/series:find", json={"item_code": "A"})
        assert len(answers) == 3 and all(answers)  # ClickHouse did answer: the key, the question, the key
        refused(ended, "support_access_wrong_state")
        refused(
            await support.ask("POST", f"forecast-runs/{run_id}/series:find", json={"item_code": "A"}),
            "support_access_wrong_state",
        )
        assert len(answers) == 3

    with_run(tenants, migrated, scenario)


def test_an_access_of_an_earlier_list_shows_no_number(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(r: Review, support: Support, run_id: UUID) -> None:
        await as_api(connect_as, migrated, support.tenant, ENDED, support.access, TENANT_ADMIN)
        for version in (1, 2):
            earlier = await allowed(r.acme, migrated, version)
            assert await copy_key_hashes(r.work, r.serving.clickhouse, r.acme, earlier) == 0
            before = Support(support.http, support.tenant, migrated, earlier)
            for method, path, body in (
                ("POST", f"forecast-runs/{run_id}/series:find", {"item_code": "A"}),
                ("GET", f"forecast-runs/{run_id}/series/1", None),
                ("POST", f"plan-versions/{uuid.uuid4()}/numbers:query", {}),
            ):
                refused(await before.ask(method, path, json=body), "support_view_not_covered")
            assert await before.reads() == []
            await as_api(connect_as, migrated, support.tenant, ENDED, earlier, TENANT_ADMIN)

    with_run(tenants, migrated, scenario)


def test_the_scheduler_and_a_worker_open_an_access(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(r: Review, support: Support, run_id: UUID) -> None:
        await as_api(connect_as, migrated, support.tenant, ENDED, support.access, TENANT_ADMIN)
        waiting = Support(support.http, support.tenant, migrated, await allowed(r.acme, migrated))
        path, body = f"forecast-runs/{run_id}/series:find", {"item_code": "A"}
        refused(await waiting.ask("POST", path, json=body), "support_numbers_opening")

        client = await connect_temporal(load_settings())
        queue = billing.BILLING_TASK_QUEUE
        worker = Worker(
            client,
            task_queue=queue,
            workflows=REGISTRY[queue].workflows,
            activities=tenancy.support_keys_activities(r.work, r.serving.clickhouse),
            interceptors=[TenantGrantInterceptor(grants(), GrantRuns.in_postgres(r.work))],
        )
        async with work_as(API) as api, worker, asyncio.timeout(60):
            only = {tenancy.KEYS_KIND: starters(api, client, grants())[tenancy.KEYS_KIND]}
            tick = await run_due(api.engine, only, while_closed=WHILE_CLOSED)
            assert (tick.started, tick.failed) == (1, 0)
            while (answer := await waiting.ask("POST", path, json=body)).status_code == 409:
                await asyncio.sleep(0.2)
        assert answer.status_code == 200 and answer.json()["series_id"] is not None
        assert await support.fetch("SELECT * FROM core.due_work WHERE kind = 'support-keys'") == []

        # And a console without an address of ClickHouse, or before the migration job, says so.
        await support.fetch("DELETE FROM tenancy.support_logins")
        refused(await waiting.ask("POST", path, json=body), "support_numbers_not_configured")
        waiting.state.numbers = None
        refused(await waiting.ask("POST", path, json=body), "support_numbers_not_configured")

    with_run(tenants, migrated, scenario)


# ---- the rows of a plan --------------------------------------------------------------------------------------- #

type Run = Callable[[Callable[[Grid, Support], Awaitable[None]]], None]


@pytest.fixture(scope="module")
def grid(file_stack: Any) -> Iterator[Run]:  # noqa: ANN401
    with asyncio.Runner() as runner:
        stack = AsyncExitStack[Any]()

        async def ready() -> tuple[Grid, Support]:
            made = await build(file_stack, stack)
            await made_ready(file_stack.database)
            http = await stack.enter_async_context(console())
            store = made.serving.clickhouse
            return made, await opened(http, made.acme, file_stack.database, made.work, store)

        try:
            made, support = runner.run(ready())
            yield lambda scenario: runner.run(scenario(made, support))  # type: ignore[arg-type]
        finally:
            runner.run(stack.aclose())


async def planned(g: Grid) -> Plan:
    """A plan on a run of its own, loaded: another test may have replaced the published one."""
    g.version = await g.plan(await g.run())
    await g.load(g.version)
    return await Plan.new(g)


def codes(row: dict[str, Any]) -> tuple[str, ...]:
    return tuple(row["codes"][key] for key in (*KEYS.values(), "demand_type"))


def expected(plan: Plan) -> dict[tuple[str, ...], tuple[list[float], list[float]]]:
    """By the codes of every series, its forecast and the plan's numbers, made here."""
    return {
        (*(keys[name] for name in KEYS), ""): (
            [float(place * 10 + lag) for lag in range(1, HORIZON + 1)],
            plan.numbers[place],
        )
        for place, keys in enumerate(series())
    }


@pytest.mark.slow
def test_a_plans_rows_are_those_of_the_grid(grid: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    """Edits by their own rows, and then in a fold with later ones."""
    monkeypatch.setattr(rules, "FOLD_ROWS", 2 * len(series()))

    async def scenario(g: Grid, support: Support) -> None:
        async def same(plan: Plan) -> None:
            rows = await support.rows(plan.id, limit=50)
            wanted = expected(plan)
            assert [codes(row) for row in rows] == sorted(wanted)
            for row in rows:
                forecast, numbers = wanted[codes(row)]
                assert row["forecast"] == forecast
                assert row["plan"] == pytest.approx(numbers, abs=1e-5)

        plan = await planned(g)
        await same(plan)
        await plan.edit("scale", 2)
        await plan.edit("delta", 70, ("location", 1, ["L1"]))
        assert await plan.folds() == []
        await same(plan)
        await plan.edit("scale", 1.5)
        assert await plan.folds()
        await plan.undo(await plan.edit("scale", 3, ("product", 1, ["I0"])))
        await same(plan)

        # An edit that waits is not in the numbers, and the answer says so.
        waits = await plan.post("scale", 9)
        assert waits.status_code == 202
        page = await support.ask("POST", f"plan-versions/{plan.id}/numbers:query", json={"limit": 1})
        assert page.json()["pending"] is True
        await same(plan)

    grid(scenario)


@pytest.mark.slow
def test_a_run_in_the_older_table_reads_the_same(grid: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario(g: Grid, support: Support) -> None:
        found = []
        for by_code in (False, True):
            monkeypatch.setattr(g.serving.clickhouse, "by_code", by_code)
            g.version = await g.plan(await g.run())
            await g.load(g.version)
            numbers = [[float(place * 10 + lag) for lag in range(1, HORIZON + 1)] for place in range(len(series()))]
            plan = Plan(g, g.version, numbers)
            await plan.edit("scale", 1.7)
            found.append([(codes(row), row["forecast"], row["plan"]) for row in await support.rows(plan.id)])
        assert found[0] == found[1] and len(found[0]) == len(series())

    grid(scenario)


@pytest.mark.slow
def test_pages_cover_every_series_once(grid: Run) -> None:
    async def scenario(g: Grid, support: Support) -> None:
        every = [codes(row) for row in await support.rows(g.version)]
        assert every == sorted({(*(keys[name] for name in KEYS), "") for keys in series()})
        assert [codes(row) for row in await support.rows(g.version, limit=7)] == every
        item, second = every[0][0], sorted({one[0] for one in every})[1]
        assert [codes(row) for row in await support.rows(g.version, limit=3, item_code=item)] == [
            one for one in every if one[0] == item
        ]
        assert [codes(row) for row in await support.rows(g.version, limit=20, from_item=second)] == [
            one for one in every if one[0] >= second
        ]
        assert await support.rows(g.version, item_code="NO") == []

        path = f"plan-versions/{g.version}/numbers:query"
        cursor = (await support.ask("POST", path, json={"limit": 1})).json()["next_cursor"]
        other = await support.ask("POST", path, json={"limit": 1, "item_code": item, "cursor": cursor})
        assert other.status_code == 400 or other.status_code == 422, other.text
        for wrong in ({"limit": 51}, {"limit": 0}, {"item_code": ""}, {"more": 1}):
            assert (await support.ask("POST", path, json=wrong)).status_code == 422

    grid(scenario)


@pytest.mark.slow
def test_a_plan_that_is_not_loaded_is_said_to_be_so_and_nothing_starts(
    grid: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(g: Grid, support: Support) -> None:
        version = await g.plan(await g.run())
        path = f"plan-versions/{version}/numbers:query"

        async def work() -> tuple[int, int]:
            due = await support.fetch("SELECT count(*) FROM core.due_work")
            sent = await support.fetch("SELECT count(*) FROM core.outbox")
            return due[0][0], sent[0][0]

        async def never(*_: Any, **__: Any) -> list[Row]:  # noqa: ANN401
            raise AssertionError("ClickHouse was asked")

        before = await work()
        with monkeypatch.context() as patched:
            patched.setattr(support.state.numbers, "query", never)
            page = (await support.ask("POST", path, json={})).json()
            assert (page["loaded_at"], page["failure_code"], page["items"], page["periods"]) == (None, None, [], [])
            await support.fetch(
                "INSERT INTO planning.grid_load_failures (tenant_id, plan_version_id, code) VALUES ($1, $2, 'lost')",
                support.tenant,
                UUID(version),
            )
            page = (await support.ask("POST", path, json={})).json()
            assert page["failure_code"] == "lost" and page["failed_at"] is not None
        assert await work() == before
        assert (
            await support.fetch(
                "SELECT 1 FROM planning.grid_loads l JOIN planning.plan_versions v "
                "ON v.run_id = l.target_id WHERE v.id = $1",
                UUID(version),
            )
            == []
        )
        assert not hasattr(support.state, "temporal")  # nor could it: the console has no client

        missing = await support.ask("POST", f"plan-versions/{uuid.uuid4()}/numbers:query", json={})
        refused(missing, "support_item_not_found", 404)

    grid(scenario)


@pytest.mark.slow
def test_what_is_hidden_is_in_no_answer(grid: Run) -> None:
    async def scenario(g: Grid, support: Support) -> None:
        plan = await planned(g)
        await plan.edit("scale", 1.7)
        answer = await support.ask("POST", f"plan-versions/{plan.id}/numbers:query", json={"limit": 2})
        page = answer.json()
        assert set(page) == {
            *("loaded_at", "failure_code", "failed_at", "pending", "periods", "items", "next_cursor"),
        }
        for row in page["items"]:
            assert set(row) == {"series_id", "codes", "forecast", "plan"}
            assert set(row["codes"]) == {*KEYS.values(), "demand_type"}
        # The reason of the edit, who made it, and the names of items, places and customers.
        for hidden in ("A test", "user-", "Item", "Place", "Customer", "Channel", "Name of", str(support.tenant)):
            assert hidden not in answer.text, hidden

    grid(scenario)


@pytest.mark.slow
def test_another_tenants_plan_is_not_found(grid: Run) -> None:
    async def scenario(g: Grid, support: Support) -> None:
        other = await opened(support.http, g.other, support.database, g.work, g.serving.clickhouse)
        path = f"plan-versions/{g.version}/numbers:query"
        refused(await other.ask("POST", path, json={}), "support_item_not_found", 404)
        assert (await support.ask("POST", path, json={})).status_code == 200

    grid(scenario)
