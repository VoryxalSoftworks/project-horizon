"""The caps of forecast runs (issue #284, 13-hosting-substrates-and-sandbox §5.3), on a migrated throwaway database and
the local stack: series in a run and runs at once, at every way to start one. Run `make up` first, then
`pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from temporalio.client import WorkflowFailureError
from test_backtest_runs import WEEKS, history, week
from test_demand_snapshots import committed
from test_forecast_runs import ACTOR, HORIZON, handle_of, manifest, with_worker
from test_ingestion import grants, new_tenant, runtime
from test_inventory_snapshots import body as balances
from test_inventory_snapshots import committed as committed_inventory
from test_run_start import body as start_body
from test_run_start import snapshot_of
from test_schedules import FIRST_DUE, MONDAYS, NOW, Scheduling, scheduling
from test_upload_routes import Api, with_api

from horizon.core.db_roles import API, WORKER
from horizon.core.http.errors import WorkflowsUnavailable
from horizon.core.http.pagination import PageParams
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.recurrence import Recurrence
from horizon.core.schedules import StartLater, due_lag, put_due, run_due, stuck_work
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.runs import StartedRuns
from horizon.modules.audit import api as audit
from horizon.modules.forecasting import api as forecasting
from horizon.modules.forecasting.application import run_places, runs, schedules
from horizon.modules.forecasting.application.run_requests import request_run
from horizon.modules.forecasting.domain.errors import RunLimitReached, TooManySeries
from horizon.modules.forecasting.domain.run_places import STARTS_KEPT, WAIT_FOR_PLACE, RunCaps, RunPlace
from horizon.modules.forecasting.domain.runs import RUN_LIFETIME, RunRequest, RunStatus
from horizon.modules.forecasting.domain.schedules import MISSED_TOPIC, SCHEDULE_KIND, scheduled_run_id
from horizon.modules.forecasting.infrastructure import run_starts_table
from horizon.modules.forecasting.workflows import first_run
from horizon.modules.forecasting.workflows.forecast_run import ForecastActivities
from horizon.modules.ingestion import api as ingestion
from horizon.modules.notifications.domain import notices

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

ONE = RunCaps(series_per_run=5000, run_concurrency=1)
SERIES = 3  # of `history()`, in many more rows
CODE = "test"
NOTHING: Any = None  # what a start would need, where no workflow starts


@dataclass
class World:
    api: UnitOfWork  # the API and the scheduler
    worker: UnitOfWork
    storage: ObjectStorage
    acme: TenantContext
    snapshot: Any
    tenants: list[TenantContext]

    def request(self, snapshot: Any = None) -> RunRequest:  # noqa: ANN401
        return RunRequest(
            scope="default",
            snapshot_id=(snapshot or self.snapshot).id,
            as_of=week(WEEKS),
            horizon=HORIZON,
            window=WEEKS,
            backtest_horizon=4,
            step=4,
            decision_lag=(2, 3),
            origins=3,
        )

    async def ask(
        self,
        run_id: uuid.UUID | None = None,
        *,
        tenant: TenantContext | None = None,
        caps: RunCaps = ONE,
        during: Callable[[], Awaitable[None]] | None = None,
    ) -> uuid.UUID:
        """A start as the API makes it. `during` is what happens while Temporal answers."""

        async def start(_: TenantContext, __: RunRequest, place: RunPlace, ___: str | None) -> uuid.UUID:
            if during is not None:
                await during()
            return place.run_id

        run_id = run_id or uuid.uuid4()
        async with self.api.transaction(tenant or self.acme) as connection:
            await request_run(
                connection, start, tenant or self.acme, self.request(), run_id, self.snapshot, caps, actor=ACTOR
            )
        return run_id

    async def register(self, run_id: uuid.UUID) -> uuid.UUID:
        await runs.register_run(
            self.worker, self.acme, run_id, manifest(self.snapshot.id), code_version=CODE, actor=ACTOR
        )
        return run_id

    async def sql(self, statement: str, **values: object) -> list[Any]:
        """As the worker's role, whose rights reach a run and its place."""
        async with self.worker.transaction(self.acme) as connection:
            found = await connection.execute(text(statement), values)
            return list(found) if found.returns_rows else []


async def counted(work: UnitOfWork, tenant: TenantContext, snapshot_id: uuid.UUID) -> int | None:
    async with work.transaction(tenant) as connection:
        return await ingestion.series_count(connection, snapshot_id)


async def ended_unregistered(work: UnitOfWork, tenant: TenantContext, run_id: uuid.UUID) -> None:
    """The last step of a run that could not be registered."""
    with pytest.raises(forecasting.RunNotFound):
        await runs.end_run(work, tenant, run_id, RunStatus.FAILED, actor=ACTOR)


def world(tenants: list[TenantContext], scenario: Callable[[World], Awaitable[None]]) -> None:
    async def main() -> None:
        acme = await new_tenant(tenants, "acme")
        snapshot = await committed(acme, history())
        async with runtime(API) as (api, _), runtime(WORKER) as (worker, storage):
            await scenario(World(api, worker, storage, acme, snapshot, tenants))

    asyncio.run(main())


# ---- series in a run ------------------------------------------------------------------------------------------ #


def test_a_snapshot_over_the_series_cap_is_refused(
    migrated: str, sd2: bytes, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HORIZON_LIMITS_SERIES_PER_RUN", "1")

    async def scenario(api: Api) -> tuple[Any, Any]:
        acme = await new_tenant(tenants, "acme")
        snapshot = await snapshot_of(api, acme, sd2)
        async with runtime(API) as (work, _):
            async with asyncio.timeout(30):  # counted by the step after the commit
                while await counted(work, acme, uuid.UUID(snapshot)) is None:
                    await asyncio.sleep(0.2)
            refused = await api.http.post("/v1/forecast-runs", json=start_body(snapshot, sd2), headers=api.caller(acme))
            asked, _ = await audit.list_events(
                work, acme, audit.EventFilter(action="forecast_run.requested"), PageParams(10, None)
            )
        return refused, asked

    refused, asked = with_api(scenario)
    assert (refused.status_code, refused.json()["code"]) == (422, "too_many_series"), refused.text
    assert asked == []


def test_a_snapshot_without_a_count_is_judged_by_its_rows(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(w: World) -> None:
        async def check(most: int) -> bool:
            async with w.api.transaction(w.acme) as connection:
                return await run_places.check_series(connection, w.snapshot, most)

        assert await counted(w.api, w.acme, w.snapshot.id) is None
        assert (await check(w.snapshot.rows), await check(w.snapshot.rows - 1)) == (True, False)
        waits = await w.ask(caps=RunCaps(1, 5))  # not settled: the worker counts

        await ingestion.profile_snapshot(w.worker, w.storage, w.acme, w.snapshot.batch_id)
        assert await check(SERIES)
        with pytest.raises(TooManySeries, match="3 series"):
            await check(SERIES - 1)
        with pytest.raises(TooManySeries):
            await w.ask(caps=RunCaps(SERIES - 1, 5))
        assert await w.ask(waits, caps=RunCaps(1, 5)) == waits  # started before anybody counted: the same answer

    world(tenants, scenario)


@pytest.mark.parametrize("known", [True, False])
def test_the_worker_fails_a_run_over_the_cap_before_it_computes(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch, known: bool
) -> None:
    """As a scheduled run: it is there as failed, with its reason, and whoever saved the schedule is told."""

    async def never(*_: object, **__: object) -> list[str]:
        raise AssertionError("it computed")

    monkeypatch.setattr(runs, "compute_run", never)

    async def scenario(client: Any, queue: str, _: Any, work: UnitOfWork, acme: TenantContext, snapshot: Any) -> None:  # noqa: ANN401
        if known:
            async with runtime(WORKER) as (_, storage):
                await ingestion.profile_snapshot(work, storage, acme, snapshot.batch_id)
        run_id = await forecasting.start_forecast_run(
            client,
            grants(),
            StartedRuns.in_postgres(work),
            acme,
            manifest(snapshot.id),
            RunPlace(uuid.uuid4(), max_series=SERIES - 1),
            requested_by="user-ana",
            task_queue=queue,
            compute_queue=queue + "-compute",
        )
        with pytest.raises(WorkflowFailureError):
            await asyncio.wait_for(handle_of(client, acme, run_id).result(), 30)
        run = await forecasting.get_run(work, acme, run_id)
        assert (run.status, run.error_code) == ("failed", "too_many_series")
        assert await counted(work, acme, snapshot.id) == SERIES  # kept for the next run
        async with work.transaction(acme) as connection:
            told = await connection.execute(text("SELECT topic, payload ->> 'requested_by' FROM core.outbox"))
            assert [tuple(row) for row in told] == [("forecasting.run_failed", "user-ana")]

    with_worker(tenants, ForecastActivities, scenario)


def test_the_worker_lets_a_run_within_the_cap_or_from_before_it_go_on(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(w: World) -> None:
        run_id = await w.register(uuid.uuid4())
        for most in (SERIES, 0):  # 0: started before the caps were enforced
            await runs.refuse_too_many_series(w.worker, w.acme, run_id, most, storage=w.storage)
        with pytest.raises(TooManySeries):
            await runs.refuse_too_many_series(w.worker, w.acme, run_id, SERIES - 1, storage=w.storage)

    world(tenants, scenario)


# ---- runs at once --------------------------------------------------------------------------------------------- #


def test_a_second_start_is_refused_while_one_runs(
    migrated: str, sd2: bytes, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through the API, where no forecast worker registers the first one."""

    async def scenario(api: Api) -> list[Any]:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        snapshot, theirs = await snapshot_of(api, acme, sd2), await snapshot_of(api, globex, sd2)

        async def post(tenant: TenantContext, data: str, key: str) -> Any:  # noqa: ANN401
            headers = {**api.caller(tenant), "Idempotency-Key": key}
            return await api.http.post("/v1/forecast-runs", json=start_body(data, sd2), headers=headers)

        answers = [await post(acme, snapshot, "a"), await post(acme, snapshot, "b"), await post(globex, theirs, "a")]
        async with runtime(WORKER) as (work, _):
            await ended_unregistered(work, acme, uuid.UUID(answers[0].json()["id"]))
        return [*answers, await post(acme, snapshot, "b")]  # a refusal is not kept for its key

    first, second, theirs, again = with_api(scenario)
    assert first.status_code == 202, first.text
    assert (second.status_code, second.json()["code"]) == (409, "run_limit_reached"), second.text
    assert theirs.status_code == 202, theirs.text
    assert again.status_code == 202, again.text


def test_a_run_no_worker_registered_holds_a_place(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(w: World) -> None:
        two = RunCaps(5000, 2)
        first = await w.ask(caps=two)
        await w.register(first)  # counted once, not as asked for and as registered
        await w.ask(caps=two)
        with pytest.raises(RunLimitReached):
            await w.ask(caps=two)

    world(tenants, scenario)


ENDS = ("completed", "failed", "cancelled", "never registered")


@pytest.mark.parametrize("how", ENDS)
def test_a_place_is_free_once_the_run_ends(migrated: str, tenants: list[TenantContext], how: str) -> None:
    async def scenario(w: World) -> None:
        run_id = await w.ask()
        if how != "never registered":
            await w.register(run_id)
        with pytest.raises(RunLimitReached):
            await w.ask()

        if how == "completed":
            await runs.complete_run(w.worker, w.acme, run_id, "0" * 64, actor=ACTOR)
        elif how == "never registered":
            await ended_unregistered(w.worker, w.acme, run_id)
        else:
            await runs.end_run(w.worker, w.acme, run_id, RunStatus(how), actor=ACTOR)
        await w.ask()

    world(tenants, scenario)


def test_a_run_that_cannot_register_frees_its_place(migrated: str, tenants: list[TenantContext]) -> None:
    """The workflow itself does it."""

    async def scenario(client: Any, queue: str, _: Any, work: UnitOfWork, acme: TenantContext, snapshot: Any) -> None:  # noqa: ANN401
        run_id = uuid.uuid4()

        async def places() -> int:
            async with runtime(API) as (api, _), api.transaction(acme) as connection:
                return await run_starts_table.unfinished_runs(connection)

        async def ask() -> None:
            async def start(place: RunPlace) -> None:
                await forecasting.start_forecast_run(
                    client,
                    grants(),
                    StartedRuns.in_postgres(work),
                    acme,
                    manifest(uuid.uuid4()),  # no such snapshot
                    place,
                    task_queue=queue,
                    compute_queue=queue + "-compute",
                )

            async with runtime(API) as (api, _), api.transaction(acme) as connection:
                await run_places.start_in_place(connection, acme, run_id, ONE, start)

        await ask()
        with pytest.raises(WorkflowFailureError):
            await asyncio.wait_for(handle_of(client, acme, run_id).result(), 30)
        assert await places() == 0

        # Its row is gone, as days later. The client repeats the start: Temporal still has the workflow, and it is over.
        async with runtime(API) as (api, _), api.transaction(acme) as connection:
            await connection.execute(text("DELETE FROM forecasting.run_starts"))
        await ask()
        assert await places() == 0

    with_worker(tenants, ForecastActivities, scenario)


@pytest.mark.parametrize("registered", [True, False])
def test_a_place_never_outlives_a_run(migrated: str, tenants: list[TenantContext], registered: bool) -> None:
    """Whatever happens to its workflow. A minute on each side: the clock of the local stack is not exact."""
    age = (
        "UPDATE forecasting.runs SET created_at = now() - CAST(:age AS interval)"
        if registered
        else "INSERT INTO forecasting.run_starts (tenant_id, run_id, requested_at) "
        "VALUES (CAST(:tenant AS uuid), gen_random_uuid(), now() - CAST(:age AS interval))"
    )

    async def scenario(w: World) -> None:
        values = {} if registered else {"tenant": str(w.acme.tenant_id)}
        if registered:
            await w.register(uuid.uuid4())
        await w.sql(age, age=RUN_LIFETIME - timedelta(minutes=1), **values)
        with pytest.raises(RunLimitReached):
            await w.ask()
        if not registered:
            await w.sql("UPDATE forecasting.run_starts SET ended_at = now()")  # the young one: only the old one is left
        await w.sql(age, age=RUN_LIFETIME + timedelta(minutes=1), **values)
        await w.ask()

    world(tenants, scenario)


def test_a_start_that_fails_holds_no_place(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(w: World) -> None:
        async def unreachable() -> None:
            raise WorkflowsUnavailable("background work cannot be started now; try again")

        with pytest.raises(WorkflowsUnavailable):
            await w.ask(during=unreachable)
        assert await w.sql("SELECT 1 FROM forecasting.run_starts") == []
        await w.ask()

    world(tenants, scenario)


@pytest.mark.parametrize("places", [1, 3])
def test_starts_at_once_take_only_the_places_there_are(
    migrated: str, tenants: list[TenantContext], places: int
) -> None:
    async def scenario(w: World) -> None:
        async def slow() -> None:
            await asyncio.sleep(0.1)

        caps = RunCaps(5000, places)
        outcomes = await asyncio.gather(*(w.ask(caps=caps, during=slow) for _ in range(6)), return_exceptions=True)
        assert sum(isinstance(one, uuid.UUID) for one in outcomes) == places
        assert sum(isinstance(one, RunLimitReached) for one in outcomes) == 6 - places
        assert len(await w.sql("SELECT 1 FROM forecasting.run_starts")) == places

    world(tenants, scenario)


def test_a_start_waits_a_short_time_for_another_and_never_for_another_tenants(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_places, "LOCK_WAIT", timedelta(milliseconds=300))

    async def scenario(w: World) -> None:
        globex = await new_tenant(w.tenants, "globex")
        begun, answered = asyncio.Event(), asyncio.Event()

        async def hang() -> None:  # Temporal does not answer
            begun.set()
            await answered.wait()

        caps = RunCaps(5000, 2)
        first = asyncio.create_task(w.ask(caps=caps, during=hang))
        await begun.wait()
        with pytest.raises(WorkflowsUnavailable, match="being started"):
            await w.ask(caps=caps)
        await w.ask(tenant=globex)
        answered.set()
        await first
        await w.ask(caps=caps)

    world(tenants, scenario)


def test_the_end_of_a_run_waits_for_the_start_that_has_not_committed(
    migrated: str, tenants: list[TenantContext]
) -> None:
    """The worker may fail a run before the transaction that started it commits. Its place must not stay behind."""

    async def scenario(w: World) -> None:
        run_id = uuid.uuid4()
        ended: list[asyncio.Task[None]] = []

        async def ends_at_once() -> None:
            ended.append(asyncio.create_task(ended_unregistered(w.worker, w.acme, run_id)))
            await asyncio.sleep(0.3)
            assert not ended[0].done()  # it waits for this transaction

        await w.ask(run_id, during=ends_at_once)
        await asyncio.wait_for(ended[0], 10)
        await w.ask()

    world(tenants, scenario)


def test_a_repeated_start_is_not_refused_by_its_own_run(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(w: World) -> None:
        first = await w.ask()
        assert await w.ask(first) == first  # asked for
        await w.register(first)
        assert await w.ask(first) == first  # registered
        await runs.end_run(w.worker, w.acme, first, RunStatus.FAILED, actor=ACTOR)
        await w.ask()
        assert await w.ask(first) == first  # over: starting it again starts nothing, so it takes no place
        with pytest.raises(RunLimitReached):
            await w.ask()

    world(tenants, scenario)


def test_another_tenants_runs_do_not_count(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(w: World) -> None:
        globex = await new_tenant(w.tenants, "globex")
        run_id = await w.ask()
        await w.register(run_id)
        await w.ask(tenant=globex)
        with pytest.raises(RunLimitReached, match="1 forecast runs"):
            await w.ask(tenant=globex)
        await ended_unregistered(w.worker, globex, run_id)  # acme's run, under globex: a row of globex's own
        with pytest.raises(RunLimitReached):
            await w.ask()

    world(tenants, scenario)


def test_a_start_forgets_the_tenants_old_ones(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(w: World) -> None:
        await w.sql(
            "INSERT INTO forecasting.run_starts (tenant_id, run_id, requested_at) "
            "SELECT CAST(:tenant AS uuid), gen_random_uuid(), now() - age * interval '1 minute' "
            "FROM unnest(CAST(:ages AS int[])) age",
            tenant=str(w.acme.tenant_id),
            ages=[int(STARTS_KEPT / timedelta(minutes=1)) + shift for shift in (-5, 5, 5000)],
        )
        await w.ask()
        assert len(await w.sql("SELECT 1 FROM forecasting.run_starts")) == 2

    world(tenants, scenario)


# ---- starts that nobody waits for ------------------------------------------------------------------------------ #


async def another_runs(s: Scheduling) -> uuid.UUID:
    """The tenant's one place is taken by a run of another scope."""
    s.caps = ONE
    run_id = uuid.uuid4()
    await runs.register_run(
        s.work, s.acme, run_id, manifest(s.snapshot.id, scope="other"), code_version=CODE, actor=ACTOR
    )
    return run_id


async def missed(s: Scheduling) -> list[Any]:
    found, _ = await audit.list_events(
        s.api_work, s.acme, audit.EventFilter(action="forecast_schedule.missed"), PageParams(10, None)
    )
    return found


async def told(s: Scheduling) -> list[dict[str, Any]]:
    """The events that tell of a start given up."""
    async with s.work.transaction(s.acme) as connection:  # the API's role may not read a payload
        found = await connection.execute(
            text("SELECT payload FROM core.outbox WHERE topic = :topic"), {"topic": MISSED_TOPIC}
        )
        return list(found.scalars())


def test_a_scheduled_start_waits_for_a_place(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(s: Scheduling) -> None:
        await s.save()
        running = await another_runs(s)
        at = FIRST_DUE + timedelta(seconds=1)
        assert (tick := await s.tick(at)) and (tick.started, tick.failed) == (0, 0)
        [row] = await s.due()
        assert (row["due_at"], row["held_until"]) == (FIRST_DUE, at + WAIT_FOR_PLACE)
        assert (row["leased_until"], row["attempts"]) == (None, 0)

        await runs.end_run(s.work, s.acme, running, RunStatus.CANCELLED, actor=ACTOR)
        await s.tick(at + WAIT_FOR_PLACE - timedelta(seconds=1))
        assert s.started.runs == []
        newer = await committed(s.acme, history(until=WEEKS + 1))
        assert (await s.tick(at + WAIT_FOR_PLACE)).started == 1
        [(_, plan, run_id)] = s.started.runs
        assert run_id == scheduled_run_id(s.acme.tenant_id, "default", FIRST_DUE)
        assert (plan.snapshot_id, plan.as_of.isoformat()) == (newer.id, "2026-12-14")
        assert await missed(s) == [] and await told(s) == []

    scheduling(tenants, scenario)


def test_a_waiting_start_is_neither_late_nor_stuck(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(s: Scheduling) -> None:
        now = datetime.now(UTC)
        every_day = Recurrence("daily", (now - timedelta(hours=1)).time().replace(microsecond=0), "UTC")
        await s.save(every_day)
        due = every_day.next_after(now - timedelta(days=1))
        engine = s.api_work.engine
        async with engine.begin() as connection:
            await connection.execute(
                text("UPDATE core.due_work SET due_at = :due, attempts = 2 WHERE kind = 'forecast-run'"), {"due": due}
            )
            await connection.execute(text("DELETE FROM core.due_work WHERE kind <> 'forecast-run'"))
        await another_runs(s)
        await run_due(engine, s.kinds())  # on the database's clock, as the scheduler
        [row] = await s.due()
        assert (row["due_at"], row["attempts"]) == (due, 0) and row["held_until"] is not None
        assert await due_lag(engine) == timedelta(0)
        assert await stuck_work(engine) == {}

    scheduling(tenants, scenario)


@pytest.mark.parametrize("late", [timedelta(minutes=-10), timedelta(minutes=5)])
def test_a_scheduled_start_that_never_got_a_place_is_recorded(
    migrated: str, tenants: list[TenantContext], late: timedelta
) -> None:
    """Looked at last a little before the next due time, or a little after: that one is never lost."""

    async def scenario(s: Scheduling) -> None:
        await s.save()
        running = await another_runs(s)
        following = FIRST_DUE + timedelta(days=7)
        async with s.work.transaction(s.acme) as connection:  # it still runs a week later, on the test's clock
            await connection.execute(text("UPDATE forecasting.runs SET created_at = now() WHERE status = 'running'"))
        await s.tick(following + late)
        [row] = await s.due()
        assert row["due_at"] == following
        [event] = await missed(s)
        assert (event.target_id, event.details) == ("default", {"due_at": FIRST_DUE.isoformat()})
        assert await told(s) == [{"scope": "default", "requested_by": None}]  # no user saved it here

        await runs.end_run(s.work, s.acme, running, RunStatus.CANCELLED, actor=ACTOR)
        await s.tick(following + timedelta(hours=1))
        assert [run_id for *_, run_id in s.started.runs] == [scheduled_run_id(s.acme.tenant_id, "default", following)]

    scheduling(tenants, scenario)


def test_who_last_saved_the_schedule_is_told_once_however_often_it_is_given_up(
    migrated: str, tenants: list[TenantContext]
) -> None:
    """The scheduler may die between giving a start up and recording that the row is done: it is taken again."""

    async def scenario(s: Scheduling) -> None:
        for user in ("ana", "bruno"):
            await schedules.save_schedule(
                s.api_work, s.acme, "default", MONDAYS, paused=False, actor=audit.Actor.user(user), now=NOW
            )
        await another_runs(s)
        give_up = s.kinds()[SCHEDULE_KIND]
        following = FIRST_DUE + timedelta(days=7)
        async with s.work.transaction(s.acme) as connection:  # it still runs a week later, on the test's clock
            await connection.execute(text("UPDATE forecasting.runs SET created_at = now() WHERE status = 'running'"))
        for late in (timedelta(0), timedelta(minutes=5)):
            assert await give_up(s.acme, "default", FIRST_DUE, following + late) == following
        assert await told(s) == [{"scope": "default", "requested_by": "bruno"}]
        assert len(await missed(s)) == 1

        await give_up(s.acme, "default", following, following + timedelta(days=7))  # another start, another notice
        assert (len(await told(s)), len(await missed(s))) == (2, 2)

    scheduling(tenants, scenario)


def test_the_notifications_module_knows_the_event_by_its_name() -> None:
    assert notices.MISSED_TOPIC == MISSED_TOPIC


def test_after_days_without_a_scheduler_the_newest_due_time_waits(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(s: Scheduling) -> None:
        await s.save(Recurrence("daily", time(9), "UTC"))
        [row] = await s.due()
        first: datetime = row["due_at"]
        running = await another_runs(s)
        now = first + timedelta(days=3, hours=6)
        await s.tick(now)  # the first is given up
        await s.tick(now)  # and today's waits
        [row] = await s.due()
        assert (row["due_at"], row["held_until"]) == (first + timedelta(days=3), now + WAIT_FOR_PLACE)
        assert len(await missed(s)) == 1

        await runs.end_run(s.work, s.acme, running, RunStatus.CANCELLED, actor=ACTOR)
        await s.tick(now + WAIT_FOR_PLACE)
        assert [run_id for *_, run_id in s.started.runs] == [
            scheduled_run_id(s.acme.tenant_id, "default", first + timedelta(days=3))
        ]

    scheduling(tenants, scenario)


def test_saving_a_waiting_schedule_ends_its_wait(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(s: Scheduling) -> None:
        await s.save()
        await another_runs(s)
        await s.tick(FIRST_DUE + timedelta(seconds=1))
        await s.save(Recurrence("daily", time(9), "UTC"))
        [row] = await s.due()
        assert row["held_until"] is None

    scheduling(tenants, scenario)


def test_schedules_that_wait_do_not_hold_back_the_tenants_newer_work(
    migrated: str, tenants: list[TenantContext]
) -> None:
    """Each time their wait ends they are old rows again, and a tick takes few rows of a tenant."""

    async def scenario(s: Scheduling) -> None:
        for number in range(7):
            await s.save(scope=f"scope-{number}")
        at = FIRST_DUE + timedelta(seconds=1)
        taken: list[str] = []

        async def wait(_: TenantContext, scope: str, __: datetime, ___: datetime) -> datetime | None:
            taken.append(scope)
            raise StartLater(WAIT_FOR_PLACE)

        async def mail(*_: object) -> datetime | None:
            taken.append("mail")
            return None

        kinds: Any = {SCHEDULE_KIND: wait, "test-mail": mail}
        engine = s.api_work.engine
        for _ in range(2):  # each of them waits
            await run_due(engine, kinds, now=at)
        assert len(taken) == 7
        async with s.api_work.transaction(s.acme) as connection:
            await put_due(connection, s.acme.tenant_id, "test-mail", "one", at + timedelta(minutes=1))
        await run_due(engine, kinds, now=at + WAIT_FOR_PLACE)
        assert "mail" in taken[7:12]

    scheduling(tenants, scenario, published=False)


def test_the_sample_waits_for_a_place(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(w: World) -> None:
        started: list[uuid.UUID] = []

        async def start(*arguments: Any, requested_by: str | None) -> uuid.UUID:  # noqa: ANN401
            started.append(arguments[-1].run_id)
            return started[-1]

        monkeypatch.setattr(first_run, "start_forecast_run", start)
        monkeypatch.setattr(first_run, "ORIGINS", 1)  # the short history of `world` holds no more
        stock = await committed_inventory(w.acme, balances(("A", week(WEEKS - 1).isoformat(), 5)))
        first = first_run.FirstRuns(w.api, NOTHING, NOTHING, NOTHING, ONE)
        run_id, running = uuid.uuid4(), await w.ask()

        async def load() -> None:
            await first.start(w.acme, run_id, snapshot_id=w.snapshot.id, inventory_snapshot_id=stock.id, actor=ACTOR)

        await load()
        assert started == []
        await ended_unregistered(w.worker, w.acme, running)
        await load()
        assert started == [run_id]

    world(tenants, scenario)
