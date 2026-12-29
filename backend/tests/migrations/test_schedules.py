"""Scheduled tenant starts (issue #270, ADR-0020), on a migrated throwaway database and the local stack: schedules
saved through the API, the scheduler's ticks, and the starts they make. Run `make up` first, then
`pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from test_backtest_runs import WEEKS, history, week
from test_demand_snapshots import committed
from test_forecast_runs import AS_OF, manifest, released, with_inventory
from test_ingestion import grants, new_tenant, runtime
from test_inventory_snapshots import body as balances
from test_inventory_snapshots import committed as committed_inventory
from test_upload_routes import VIEWER, Api, HeaderIdentity

from horizon.core import schedules as core_schedules
from horizon.core.db_roles import API, WORKER
from horizon.core.recurrence import Recurrence
from horizon.core.schedules import LEASE, SCAN_FACTOR, STUCK_AFTER, due_lag, put_due, run_due, stuck_work
from horizon.core.settings import load_settings
from horizon.core.temporal import connect
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.conventions import workflow_id
from horizon.entrypoints.api import create_app
from horizon.entrypoints.scheduler import starters
from horizon.modules.audit import api as audit
from horizon.modules.forecasting import api as forecasting
from horizon.modules.forecasting.application import schedules
from horizon.modules.forecasting.domain.run_places import RunCaps, RunPlace
from horizon.modules.forecasting.domain.runs import RunManifest, compared_with
from horizon.modules.forecasting.domain.schedules import SCHEDULE_KIND, scheduled_run_id

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

ACTOR = audit.Actor.system("t-test:schedules:test")
CAPS = RunCaps(series_per_run=5000, run_concurrency=100)  # the starts here end nowhere; test_run_caps.py has one place
MONDAYS = Recurrence("weekly", time(6), "America/Sao_Paulo", weekday=0)
NOW = datetime(2026, 12, 13, 12, tzinfo=UTC)  # a Sunday
FIRST_DUE = datetime(2026, 12, 14, 9, tzinfo=UTC)  # Monday 06:00 in São Paulo


@dataclass
class Started:
    """A start that records instead of starting a workflow."""

    runs: list[tuple[uuid.UUID, RunManifest, uuid.UUID]] = field(default_factory=list)

    asked_by: list[str | None] = field(default_factory=list)

    async def __call__(self, context: TenantContext, plan: RunManifest, place: RunPlace, saved_by: str | None) -> None:
        self.runs.append((context.tenant_id, plan, place.run_id))
        self.asked_by.append(saved_by)


@dataclass
class Scheduling:
    api_work: UnitOfWork  # the scheduler and the API run as api_rt
    work: UnitOfWork
    acme: TenantContext
    snapshot: Any
    tenants: list[TenantContext]
    published: uuid.UUID | None = None
    started: Started = field(default_factory=Started)
    caps: RunCaps = CAPS

    def kinds(self) -> dict[str, Any]:
        async def start(context: TenantContext, scope: str, due_at: datetime, now: datetime) -> datetime | None:
            return await schedules.start_scheduled_run(
                self.api_work, self.started, context, scope, due_at, now, self.caps
            )

        return {SCHEDULE_KIND: start}

    async def tick(self, now: datetime, **limits: int) -> Any:  # noqa: ANN401
        return await run_due(self.api_work.engine, self.kinds(), now=now, **limits)

    async def save(self, recurrence: Recurrence = MONDAYS, *, scope: str = "default", paused: bool = False) -> None:
        await schedules.save_schedule(self.api_work, self.acme, scope, recurrence, paused=paused, actor=ACTOR, now=NOW)

    async def due(self) -> list[dict[str, Any]]:
        async with self.api_work.engine.connect() as connection:
            # The schedules' rows: a completed run's event makes an outbox row too (#271).
            found = await connection.execute(
                text("SELECT * FROM core.due_work WHERE kind <> 'outbox-dispatch' ORDER BY tenant_id, item_id")
            )
            return [dict(row) for row in found.mappings()]


def scheduling(
    tenants: list[TenantContext], scenario: Callable[[Scheduling], Awaitable[None]], *, published: bool = True
) -> None:
    async def main() -> None:
        acme = await new_tenant(tenants, "acme")
        snapshot = await committed(acme, history())
        async with runtime(WORKER) as (work, storage), runtime(API) as (api_work, _):
            run_id = await released(work, storage, acme, manifest(snapshot.id)) if published else None
            await scenario(Scheduling(api_work, work, acme, snapshot, tenants, run_id))

    asyncio.run(main())


def test_a_schedule_starts_runs_with_new_ids(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(s: Scheduling) -> None:
        await s.save()
        first = await s.tick(FIRST_DUE + timedelta(seconds=1))
        second = await s.tick(FIRST_DUE + timedelta(days=7, seconds=1))

        assert (first.started, second.started) == (1, 1)
        (tenant_a, plan_a, run_a), (tenant_b, plan_b, run_b) = s.started.runs
        assert tenant_a == tenant_b == s.acme.tenant_id and run_a != run_b
        assert run_a == scheduled_run_id(s.acme.tenant_id, "default", FIRST_DUE)
        # the published run repeated on the newest snapshot, as of the due date's week (Mondays)
        assert (plan_a.scope, plan_a.snapshot_id, plan_a.as_of.isoformat()) == ("default", s.snapshot.id, "2026-12-14")
        assert plan_b.as_of.isoformat() == "2026-12-21"
        assert (plan_a.horizon, dict(plan_a.configuration)) == (
            manifest(s.snapshot.id).horizon,
            compared_with(manifest(s.snapshot.id).configuration, s.published),
        )

    scheduling(tenants, scenario)


def test_a_scheduled_run_is_asked_for_by_the_user_who_last_saved_it(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(s: Scheduling) -> None:
        for weeks, actor in enumerate((audit.Actor.user("ana"), audit.Actor.user("bruno"), ACTOR)):
            await schedules.save_schedule(
                s.api_work, s.acme, "default", MONDAYS, paused=False, actor=actor, now=NOW + timedelta(days=7 * weeks)
            )
            await s.tick(FIRST_DUE + timedelta(days=7 * weeks, seconds=1))

        assert s.started.asked_by == ["ana", "bruno", None]  # the last was saved by no user

    scheduling(tenants, scenario)


def test_a_new_snapshot_is_used_by_the_next_start(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(s: Scheduling) -> None:
        await s.save()
        newer = await committed(s.acme, b"sku,week,qty\nA," + str(week(40)).encode() + b",12\n")
        await s.tick(FIRST_DUE + timedelta(seconds=1))

        assert s.started.runs[0][1].snapshot_id == newer.id

    scheduling(tenants, scenario)


def test_a_scheduled_run_takes_the_newest_inventory_when_its_published_run_had_one(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(s: Scheduling) -> None:
        await s.save()
        older = await committed_inventory(s.acme, balances(("A", week(20), 0)))
        await s.tick(FIRST_DUE + timedelta(seconds=1))
        assert s.started.runs[0][1].inventory_snapshot_id is None  # the published run had none

        async with runtime(WORKER) as (work, storage):
            published = await released(work, storage, s.acme, with_inventory(s.snapshot.id, older.id))
        newer = await committed_inventory(s.acme, balances(("A", week(21), 0)))
        await s.tick(FIRST_DUE + timedelta(days=7, seconds=1))
        plan = s.started.runs[1][1]
        assert plan.inventory_snapshot_id == newer.id
        repeated = with_inventory(s.snapshot.id, older.id).configuration
        assert dict(plan.configuration) == compared_with(repeated, published)

    scheduling(tenants, scenario)


def test_missed_periods_start_once(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(s: Scheduling) -> None:
        await s.save()
        three_weeks_late = FIRST_DUE + timedelta(days=21, hours=1)
        late = await s.tick(three_weeks_late)
        again = await s.tick(three_weeks_late + timedelta(minutes=1))

        assert (late.started, again.started) == (1, 0)
        assert [row["due_at"] for row in await s.due()] == [MONDAYS.next_after(three_weeks_late)]

    scheduling(tenants, scenario)


def test_pausing_a_schedule_stops_its_starts(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(s: Scheduling) -> None:
        await s.save()
        await s.save(paused=True)
        paused = await s.tick(FIRST_DUE + timedelta(days=30))
        await s.save()
        resumed = await s.tick(FIRST_DUE + timedelta(seconds=1))

        assert (paused.started, resumed.started) == (0, 1)

    scheduling(tenants, scenario)


def test_a_scope_without_a_published_run_is_skipped_and_stays_scheduled(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(s: Scheduling) -> None:
        await s.save()
        tick = await s.tick(FIRST_DUE + timedelta(seconds=1))

        assert tick.started == 1 and s.started.runs == []
        assert [row["due_at"] for row in await s.due()] == [FIRST_DUE + timedelta(days=7)]

    scheduling(tenants, scenario, published=False)


def test_a_forged_due_row_starts_nothing_for_another_tenant(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(s: Scheduling) -> None:
        await s.save()
        globex = await new_tenant(s.tenants, "globex")
        async with s.api_work.engine.begin() as connection:  # a row naming acme's scope under globex
            await put_due(connection, globex.tenant_id, SCHEDULE_KIND, "default", FIRST_DUE)

        await s.tick(FIRST_DUE + timedelta(seconds=1))

        assert {tenant for tenant, _, _ in s.started.runs} == {s.acme.tenant_id}  # acme's own start only
        assert {row["tenant_id"] for row in await s.due()} == {s.acme.tenant_id}  # globex's row is gone

    scheduling(tenants, scenario)


def test_replicas_racing_start_a_due_schedule_once(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(s: Scheduling) -> None:
        await s.save()
        due = FIRST_DUE + timedelta(seconds=1)
        ticks = await asyncio.gather(*(s.tick(due) for _ in range(4)))

        assert sum(tick.started for tick in ticks) == 1 and len(s.started.runs) == 1

    scheduling(tenants, scenario)


def test_one_tenant_with_much_due_does_not_hold_back_another(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(s: Scheduling) -> None:
        globex = await new_tenant(s.tenants, "globex")
        taken: list[uuid.UUID] = []

        async def record(context: TenantContext, item: str, due_at: datetime, now: datetime) -> datetime | None:
            taken.append(context.tenant_id)
            return None

        async with s.api_work.engine.begin() as connection:
            for number in range(20):  # acme's 20 rows are all older than globex's one
                await put_due(connection, s.acme.tenant_id, "test-kind", f"item-{number}", NOW - timedelta(hours=2))
            await put_due(connection, globex.tenant_id, "test-kind", "item-0", NOW - timedelta(hours=1))
        await run_due(s.api_work.engine, {"test-kind": record}, now=NOW, limit=6, per_tenant=5)

        assert taken.count(s.acme.tenant_id) == 5 and taken.count(globex.tenant_id) == 1

    scheduling(tenants, scenario, published=False)


def test_a_failed_start_is_tried_again_after_its_lease(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(s: Scheduling) -> None:
        calls: list[datetime] = []

        async def flaky(context: TenantContext, item: str, due_at: datetime, now: datetime) -> datetime | None:
            calls.append(now)
            if len(calls) == 1:
                raise RuntimeError("Temporal is down")
            return None

        async with s.api_work.engine.begin() as connection:
            await put_due(connection, s.acme.tenant_id, "test-kind", "item-0", NOW)
        failed = await run_due(s.api_work.engine, {"test-kind": flaky}, now=NOW)
        held = await run_due(s.api_work.engine, {"test-kind": flaky}, now=NOW + LEASE / 2)
        retried = await run_due(s.api_work.engine, {"test-kind": flaky}, now=NOW + LEASE)

        assert (failed.failed, held.started, retried.started) == (1, 0, 1)

    scheduling(tenants, scenario, published=False)


def test_a_stopping_scheduler_gives_back_the_rows_it_did_not_begin(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(s: Scheduling) -> None:
        stop, finished = asyncio.Event(), list[str]()

        async def slow(context: TenantContext, item: str, due_at: datetime, now: datetime) -> datetime | None:
            stop.set()  # SIGTERM while the first ones start
            await asyncio.sleep(0.05)
            finished.append(item)
            return None

        items = await a_backlog(s, 30)
        kinds = {"test-kind": slow}
        tick = await run_due(s.api_work.engine, kinds, limit=30, per_tenant=30, at_once=4, stop=stop)
        assert (tick.started, tick.failed) == (4, 0)  # what had begun ended

        async with s.api_work.engine.connect() as connection:
            left = await connection.execute(
                text("SELECT item_id, leased_until FROM core.due_work WHERE kind = 'test-kind'")
            )
            rows = {row.item_id: row.leased_until for row in left}
        assert sorted([*rows, *finished]) == sorted(items) and set(rows.values()) == {None}

    scheduling(tenants, scenario, published=False)


def test_a_tick_whose_starts_hang_ends_and_gives_the_others_back(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(s: Scheduling) -> None:
        async def hanging(context: TenantContext, item: str, due_at: datetime, now: datetime) -> datetime | None:
            await asyncio.sleep(3600)
            return None

        monkeypatch.setattr(core_schedules, "START_TIMEOUT", timedelta(seconds=0.5))
        monkeypatch.setattr(core_schedules, "BEGIN_WITHIN", timedelta(seconds=0.2))
        await a_backlog(s, 30)
        tick = await run_due(s.api_work.engine, {"test-kind": hanging}, limit=30, per_tenant=30, at_once=4)

        assert (tick.started, tick.failed) == (0, 4)
        async with s.api_work.engine.connect() as connection:
            free = await connection.execute(
                text("SELECT count(*) FROM core.due_work WHERE kind = 'test-kind' AND leased_until IS NULL")
            )
            assert free.scalar() == 26

    scheduling(tenants, scenario, published=False)


def test_a_row_waiting_after_a_failure_is_not_lag(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(s: Scheduling) -> None:
        async def broken(context: TenantContext, item: str, due_at: datetime, now: datetime) -> datetime | None:
            raise RuntimeError("this tenant's start fails")

        engine, hour = s.api_work.engine, timedelta(hours=1)
        async with engine.begin() as connection:
            await put_due(connection, s.acme.tenant_id, "test-kind", "item", datetime.now(UTC) - hour)
        assert hour <= await due_lag(engine) < 2 * hour  # nobody has tried it

        for attempt in range(1, STUCK_AFTER + 1):
            await run_due(engine, {"test-kind": broken})
            assert await due_lag(engine) == timedelta(0)
            assert await stuck_work(engine) == ({"test-kind": 1} if attempt == STUCK_AFTER else {})
            async with engine.begin() as connection:  # its wait ended five minutes ago, and nobody took it
                await connection.execute(text("UPDATE core.due_work SET leased_until = now() - interval '5 minutes'"))
            assert timedelta(minutes=5) <= await due_lag(engine) < timedelta(minutes=6)

    scheduling(tenants, scenario, published=False)


def test_a_scheduled_start_has_its_own_workflow_and_a_grant_for_the_runs_budget(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(s: Scheduling) -> None:
        issuer = grants()
        issued: list[tuple[str, timedelta]] = []
        real = type(issuer).issue

        async def spy(self: Any, context: TenantContext, wid: str, ttl: timedelta = timedelta(hours=24)) -> Any:  # noqa: ANN401
            issued.append((wid, ttl))
            return await real(self, context, wid, ttl)

        monkeypatch.setattr(type(issuer), "issue", spy)
        client = await connect(load_settings())
        await s.save()
        await run_due(
            s.api_work.engine, starters(s.api_work, client, issuer, caps=CAPS), now=FIRST_DUE + timedelta(seconds=1)
        )
        run_id = scheduled_run_id(s.acme.tenant_id, "default", FIRST_DUE)
        expected = workflow_id(str(s.acme.tenant_id), forecasting.RUN_KIND, str(run_id))
        handle = client.get_workflow_handle(expected)
        try:
            described = await handle.describe()  # no worker here: the run waits on its queue
            assert issued == [(expected, forecasting.RUN_BUDGET)]
            assert described.id == expected
        finally:
            await handle.terminate("test")

    scheduling(tenants, scenario)


# ---- the API ------------------------------------------------------------------------------------------------- #


def with_api(
    tenants: list[TenantContext], scenario: Callable[[Api, TenantContext, UnitOfWork], Awaitable[None]]
) -> None:
    async def main() -> None:
        acme = await new_tenant(tenants, "acme")
        app = create_app(load_settings())
        app.add_middleware(HeaderIdentity)
        async with (
            runtime(API) as (api_work, _),
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api") as http,
        ):
            await scenario(Api(http, app), acme, api_work)

    asyncio.run(main())


WEEKLY = {"every": "weekly", "weekday": 0, "time": "06:00", "time_zone": "America/Sao_Paulo"}


def test_a_planning_admin_saves_a_schedule_that_any_role_reads(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api, acme: TenantContext, work: UnitOfWork) -> None:
        saved = await api.http.put("/v1/forecast-schedules/default", json=WEEKLY, headers=api.caller(acme))
        listed = await api.http.get("/v1/forecast-schedules", headers=api.caller(acme, VIEWER))
        refused = await api.http.put("/v1/forecast-schedules/default", json=WEEKLY, headers=api.caller(acme, VIEWER))

        assert saved.status_code == 200, saved.text
        assert [(row["scope"], row["every"], row["weekday"], row["time"]) for row in listed.json()["items"]] == [
            ("default", "weekly", 0, "06:00:00")
        ]
        assert refused.status_code == 403

    with_api(tenants, scenario)


def test_schedules_are_isolated_per_tenant(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api, acme: TenantContext, work: UnitOfWork) -> None:
        globex = await new_tenant(tenants, "globex")
        await api.http.put("/v1/forecast-schedules/default", json=WEEKLY, headers=api.caller(acme))

        seen = await api.http.get("/v1/forecast-schedules", headers=api.caller(globex, VIEWER))
        deleted = await api.http.delete("/v1/forecast-schedules/default", headers=api.caller(globex))
        still = await api.http.get("/v1/forecast-schedules", headers=api.caller(acme, VIEWER))

        assert seen.json()["items"] == [] and deleted.status_code == 404
        assert deleted.json()["code"] == "forecast_schedule_not_found"
        assert [row["scope"] for row in still.json()["items"]] == ["default"]

    with_api(tenants, scenario)


@pytest.mark.parametrize(
    "body",
    [
        WEEKLY | {"weekday": None},
        WEEKLY | {"every": "daily"},
        WEEKLY | {"time_zone": "Mars/Olympus"},
        WEEKLY | {"every": "hourly"},
    ],
)
def test_a_schedule_that_cannot_be_due_is_refused(
    migrated: str, tenants: list[TenantContext], body: dict[str, Any]
) -> None:
    async def scenario(api: Api, acme: TenantContext, work: UnitOfWork) -> None:
        answer = await api.http.put("/v1/forecast-schedules/default", json=body, headers=api.caller(acme))

        assert answer.status_code == 422

    with_api(tenants, scenario)


def test_deleting_a_schedule_stops_it_and_is_audited(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api, acme: TenantContext, work: UnitOfWork) -> None:
        await api.http.put("/v1/forecast-schedules/default", json=WEEKLY, headers=api.caller(acme))
        deleted = await api.http.delete("/v1/forecast-schedules/default", headers=api.caller(acme))
        async with work.engine.connect() as connection:
            due = (await connection.execute(text("SELECT count(*) FROM core.due_work"))).scalar()
        async with work.transaction(acme) as connection:
            actions = (
                (await connection.execute(text("SELECT action FROM audit.events ORDER BY occurred_at"))).scalars().all()
            )

        assert deleted.status_code == 204 and due == 0
        assert [a for a in actions if a.startswith("forecast_schedule.")] == [
            "forecast_schedule.saved",
            "forecast_schedule.deleted",
        ]

    with_api(tenants, scenario)


def test_a_start_that_would_repeat_an_existing_run_is_skipped(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(s: Scheduling) -> None:
        daily = Recurrence("daily", time(6), "America/Sao_Paulo")
        published_week = datetime.combine(AS_OF, time(), tzinfo=UTC)  # the published run's snapshot and as-of
        await schedules.save_schedule(
            s.api_work, s.acme, "default", daily, paused=False, actor=ACTOR, now=published_week
        )
        due = daily.next_after(published_week)
        tick = await s.tick(due + timedelta(seconds=1))

        assert tick.started == 1 and s.started.runs == []
        assert [row["due_at"] for row in await s.due()] == [daily.next_after(due + timedelta(seconds=1))]

    scheduling(tenants, scenario)


def test_a_scheduled_run_compares_with_the_published_one_and_does_not_repeat_it(
    migrated: str, tenants: list[TenantContext]
) -> None:
    """A daily schedule on weekly data: the first start of a week makes a run, compared with the week before's. Once it
    is published, the next day's would be compared with it, and is still the same run."""

    async def main() -> None:
        acme = await new_tenant(tenants, "acme")
        snapshot = await committed(acme, history())
        daily = Recurrence("daily", time(6), "America/Sao_Paulo")
        monday = datetime.combine(AS_OF, time(), tzinfo=UTC)
        async with runtime(WORKER) as (work, storage), runtime(API) as (api_work, _):
            first = await released(work, storage, acme, manifest(snapshot.id, as_of=week(WEEKS - 1)))
            s = Scheduling(api_work, work, acme, snapshot, tenants, first)
            await schedules.save_schedule(api_work, acme, "default", daily, paused=False, actor=ACTOR, now=monday)
            due = daily.next_after(monday)
            await s.tick(due + timedelta(seconds=1))
            [(_, plan, _)] = s.started.runs
            assert plan.as_of == AS_OF
            assert plan.configuration["stability"] == {"previous_run": str(first), "margin": 0.05}

            await released(work, storage, acme, plan)
            tick = await s.tick(daily.next_after(due) + timedelta(seconds=1))
            assert tick.started == 1 and len(s.started.runs) == 1

    asyncio.run(main())


def test_a_due_row_at_a_time_its_schedule_never_has_starts_nothing(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(s: Scheduling) -> None:
        await s.save()
        async with s.api_work.engine.begin() as connection:  # a Tuesday 03:17, not a Monday at 06:00
            await put_due(
                connection, s.acme.tenant_id, SCHEDULE_KIND, "default", FIRST_DUE - timedelta(days=6, hours=6)
            )
        await s.tick(FIRST_DUE - timedelta(days=5))

        assert s.started.runs == []
        assert [row["due_at"] for row in await s.due()] == [FIRST_DUE]

    scheduling(tenants, scenario)


def test_saving_a_schedule_again_unchanged_keeps_its_due_start(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(s: Scheduling) -> None:
        await s.save()
        late = FIRST_DUE + timedelta(seconds=10)  # saved again after the due time, before the tick
        await schedules.save_schedule(s.api_work, s.acme, "default", MONDAYS, paused=False, actor=ACTOR, now=late)
        tick = await s.tick(late + timedelta(seconds=1))

        assert tick.started == 1 and len(s.started.runs) == 1

    scheduling(tenants, scenario)


def test_a_kind_without_a_starter_is_left_for_one_that_has_it(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(s: Scheduling) -> None:
        taken: list[str] = []

        async def record(context: TenantContext, item: str, due_at: datetime, now: datetime) -> datetime | None:
            taken.append(item)
            return None

        async with s.api_work.engine.begin() as connection:
            for number in range(10):  # older rows of a kind this build does not start
                await put_due(connection, s.acme.tenant_id, "future-kind", f"old-{number}", NOW - timedelta(days=1))
            await put_due(connection, s.acme.tenant_id, "test-kind", "new", NOW)
        await run_due(s.api_work.engine, {"test-kind": record}, now=NOW, limit=2, per_tenant=2)

        assert taken == ["new"]
        async with s.api_work.engine.connect() as connection:
            leased = await connection.execute(text("SELECT count(*) FROM core.due_work WHERE leased_until IS NOT NULL"))
            assert leased.scalar() == 0

    scheduling(tenants, scenario, published=False)


def test_replicas_take_disjoint_rows_and_a_backlog_is_drained(migrated: str, tenants: list[TenantContext]) -> None:
    # A tick locks up to limit * SCAN_FACTOR rows while it leases, more than it takes, so a tick that starts meanwhile
    # may find none free. With twice as many due, both fill up, however they overlap.
    limit = 20
    backlog = 2 * limit * SCAN_FACTOR

    async def scenario(s: Scheduling) -> None:
        taken: list[str] = []

        async def slow(context: TenantContext, item: str, due_at: datetime, now: datetime) -> datetime | None:
            await asyncio.sleep(0.01)
            taken.append(item)
            return None

        items = await a_backlog(s, backlog)
        first = await asyncio.gather(
            *(run_due(s.api_work.engine, {"test-kind": slow}, now=NOW, limit=limit, per_tenant=5) for _ in range(2))
        )
        rest = await run_due(s.api_work.engine, {"test-kind": slow}, now=NOW, limit=backlog, per_tenant=backlog)

        assert all(tick.full for tick in first) and not rest.full
        assert sorted(taken) == sorted(items)  # each once, none left

    scheduling(tenants, scenario, published=False)


def test_a_replica_passes_over_the_rows_another_is_leasing(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(s: Scheduling) -> None:
        taken: list[str] = []

        async def record(context: TenantContext, item: str, due_at: datetime, now: datetime) -> datetime | None:
            taken.append(item)
            return None

        items = await a_backlog(s, 30)
        async with s.api_work.engine.connect() as other:  # a replica in the middle of its lease
            locked = await other.execute(
                text("SELECT item_id FROM core.due_work WHERE kind = 'test-kind' LIMIT 10 FOR UPDATE")
            )
            held = set(locked.scalars())
            async with asyncio.timeout(10):  # it does not wait for the other
                tick = await run_due(s.api_work.engine, {"test-kind": record}, now=NOW, limit=30, per_tenant=30)
            assert len(held) == 10 and tick.started == 20
            assert sorted(taken) == sorted(set(items) - held)
            await other.rollback()
        await run_due(s.api_work.engine, {"test-kind": record}, now=NOW, limit=30, per_tenant=30)

        assert sorted(taken) == sorted(items)  # the rows let go are taken next, each once

    scheduling(tenants, scenario, published=False)


async def a_backlog(s: Scheduling, rows: int) -> list[str]:
    """`rows` items due at once, shared out among ten tenants."""
    owners = [await new_tenant(s.tenants, f"tenant-{number}") for number in range(10)]
    items = [f"item-{number}" for number in range(rows)]
    async with s.api_work.engine.begin() as connection:
        for number, item in enumerate(items):
            await put_due(connection, owners[number % 10].tenant_id, "test-kind", item, NOW)
    return items


def with_limit(monkeypatch: pytest.MonkeyPatch, limit: int) -> None:
    monkeypatch.setattr(schedules, "MAX_SCHEDULES", limit)


def test_a_tenant_has_a_limited_number_of_schedules(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    with_limit(monkeypatch, 2)

    async def scenario(api: Api, acme: TenantContext, work: UnitOfWork) -> None:
        answers = [
            await api.http.put(f"/v1/forecast-schedules/{scope}", json=WEEKLY, headers=api.caller(acme))
            for scope in ("a", "b", "c", "a")
        ]

        assert [answer.status_code for answer in answers] == [200, 200, 409, 200]  # changing one is not a new one
        assert answers[2].json()["code"] == "schedule_limit_reached"

    with_api(tenants, scenario)


@pytest.mark.parametrize(("scope", "status"), [("a" * 64, 200), ("a" * 65, 422), ("Default", 422), ("9a", 422)])
def test_a_scope_is_checked_before_it_is_stored(
    migrated: str, tenants: list[TenantContext], scope: str, status: int
) -> None:
    async def scenario(api: Api, acme: TenantContext, work: UnitOfWork) -> None:
        answer = await api.http.put(f"/v1/forecast-schedules/{scope}", json=WEEKLY, headers=api.caller(acme))

        assert answer.status_code == status, answer.text
        if status == 422:
            assert answer.headers["content-type"].startswith("application/problem+json")

    with_api(tenants, scenario)
