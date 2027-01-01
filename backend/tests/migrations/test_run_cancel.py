"""Cancelling a forecast run (issue #636), on a migrated throwaway database and the local stack: the route, and who wins
when a cancellation meets a step of the run. Run `make up` first, then `pytest -m integration`."""
# ci: about 70 s

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

import pytest
from temporalio import activity
from temporalio.api.enums.v1 import EventType
from temporalio.client import Client, WorkflowFailureError, WorkflowHandle
from temporalio.service import RPCError, RPCStatusCode
from temporalio.worker import Replayer, Worker
from test_backtest_runs import SETTINGS
from test_forecast_runs import ACTOR, COMPUTE, RUN_SETTINGS, handle_of, manifest, with_worker
from test_ingestion import grants, new_tenant, runtime
from test_run_caps import ONE, World, world
from test_run_start import body as start_body
from test_run_start import snapshot_of
from test_upload_routes import VIEWER, Api, with_api

from horizon.core.db_roles import API, WORKER
from horizon.core.http.errors import WorkflowsUnavailable
from horizon.core.http.pagination import PageParams
from horizon.core.settings import load_settings
from horizon.core.temporal import connect
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.runs import GrantRuns, StartedRuns
from horizon.modules.audit import api as audit
from horizon.modules.forecasting import api as forecasting
from horizon.modules.forecasting.application import run_places, runs
from horizon.modules.forecasting.application.run_requests import cancel_run
from horizon.modules.forecasting.domain.run_places import RunPlace
from horizon.modules.forecasting.domain.runs import RunManifest, RunNotFound, RunNotRunning, RunStatus
from horizon.modules.forecasting.infrastructure import run_starts_table, runs_table
from horizon.modules.forecasting.workflows.forecast_run import (
    CompleteInput,
    EndInput,
    ForecastActivities,
)
from horizon.modules.forecasting.workflows.run_input import RunInput

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

ASKED = "forecast_run.cancel_requested"


async def requests_to_cancel(work: UnitOfWork, tenant: TenantContext) -> list[Any]:
    return list((await audit.list_events(work, tenant, audit.EventFilter(action=ASKED), PageParams(10, None)))[0])


async def places_taken(tenant: TenantContext) -> int:
    async with runtime(API) as (api, _), api.transaction(tenant) as connection:
        return await run_starts_table.unfinished_runs(connection)


async def start(
    client: Client, queue: str, work: UnitOfWork, tenant: TenantContext, plan: RunManifest, run_id: uuid.UUID
) -> None:
    """In a place, as every start."""

    async def begin(place: RunPlace) -> None:
        await forecasting.start_forecast_run(
            client,
            grants(),
            StartedRuns.in_postgres(work),
            tenant,
            plan,
            place,
            task_queue=queue,
            compute_queue=queue + COMPUTE,
        )

    async with runtime(API) as (api, _), api.transaction(tenant) as connection:
        await run_places.start_in_place(connection, tenant, run_id, ONE, begin)


# ---- the route ------------------------------------------------------------------------------------------------ #


def test_a_planner_cancels_a_run_that_no_worker_registered(
    migrated: str, sd2: bytes, tenants: list[TenantContext]
) -> None:
    async def scenario(api: Api) -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        snapshot = await snapshot_of(api, acme, sd2)
        started = await api.http.post("/v1/forecast-runs", json=start_body(snapshot, sd2), headers=api.caller(acme))
        run_id = started.json()["id"]

        async def cancel(run: str, headers: dict[str, str]) -> Any:  # noqa: ANN401
            return await api.http.post(f"/v1/forecast-runs/{run}:cancel", headers=headers)

        viewer = await cancel(run_id, api.caller(acme, VIEWER))
        assert viewer.status_code == 403
        for refused in (await cancel(run_id, api.caller(globex)), await cancel(str(uuid.uuid4()), api.caller(acme))):
            assert (refused.status_code, refused.json()["code"]) == (404, "run_not_found")
        async with runtime(API) as (work, _):
            assert await requests_to_cancel(work, acme) == []

            asked = await cancel(run_id, {**api.caller(acme), "x-test-user": "user-ana"})
            assert (asked.status_code, asked.json()) == (202, {"id": run_id}), asked.text
            assert asked.headers["location"] == f"/v1/forecast-runs/{run_id}"
            [event] = await requests_to_cancel(work, acme)
            assert (event.target_id, event.actor_id) == (run_id, "user-ana")
            assert await requests_to_cancel(work, globex) == []
        assert (await cancel(run_id, api.caller(acme))).status_code == 202  # asked again

    with_api(scenario)


@pytest.mark.parametrize("how", ["completed", "failed", "cancelled", "never registered", "without a workflow"])
def test_a_run_that_ended_is_left_as_it_is(migrated: str, sd2: bytes, tenants: list[TenantContext], how: str) -> None:
    async def scenario(api: Api) -> None:
        acme = await new_tenant(tenants, "acme")
        snapshot = uuid.UUID(await snapshot_of(api, acme, sd2))
        run_id = uuid.uuid4()
        async with runtime(WORKER) as (work, _):
            if how == "never registered":
                with pytest.raises(RunNotFound):
                    await runs.end_run(work, acme, run_id, RunStatus.CANCELLED, actor=ACTOR)
            else:
                await runs.register_run(work, acme, run_id, manifest(snapshot), code_version="test", actor=ACTOR)
            if how == "completed":
                await runs.complete_run(work, acme, run_id, "0" * 64, actor=ACTOR)
            elif how in ("failed", "cancelled"):
                await runs.end_run(work, acme, run_id, RunStatus(how), actor=ACTOR)

            async def found() -> Any:  # noqa: ANN401
                async with work.transaction(acme) as connection:
                    return await runs_table.get_run(connection, run_id)

            before = await found()
            refused = await api.http.post(f"/v1/forecast-runs/{run_id}:cancel", headers=api.caller(acme))
            assert (refused.status_code, refused.json()["code"]) == (409, "run_not_running"), refused.text
            assert await found() == before
        async with runtime(API) as (reader, _):
            assert await requests_to_cancel(reader, acme) == []

    with_api(scenario)


def test_without_temporal_nothing_is_recorded(migrated: str, tenants: list[TenantContext]) -> None:
    class Away:
        def get_workflow_handle(self, _: str) -> Away:
            return self

        async def cancel(self) -> None:
            raise RPCError("away", RPCStatusCode.UNAVAILABLE, b"")

    async def scenario(w: World) -> None:
        run_id = await w.ask()

        async def cancel(context: TenantContext, run: uuid.UUID) -> None:
            await forecasting.cancel_forecast_run(Away(), context, run)  # type: ignore[arg-type]

        with pytest.raises(WorkflowsUnavailable):
            async with w.api.transaction(w.acme) as connection:
                await cancel_run(connection, cancel, w.acme, run_id, actor=ACTOR)
        assert await requests_to_cancel(w.api, w.acme) == []

    world(tenants, scenario)


# ---- a cancellation that meets a step ------------------------------------------------------------------------- #


class Held(ForecastActivities):
    """One step stops, before its work or after it, until the test lets it go on."""

    step = ""
    after = False

    def __init__(self, *args: Any) -> None:  # noqa: ANN401
        super().__init__(*args)
        self.reached, self.release, self.left = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def _hold[Result](self, step: str, work: Callable[[], Awaitable[Result]]) -> Result:
        if step != self.step:
            return await work()
        try:
            if self.after:
                done = await work()
            self.reached.set()
            await self.release.wait()
            return done if self.after else await work()
        finally:
            self.left.set()

    @activity.defn(name="forecasting.register")
    async def register(self, arg: RunInput) -> str:
        return await self._hold("register", lambda: ForecastActivities.register(self, arg))

    @activity.defn(name="forecasting.complete")
    async def complete(self, arg: CompleteInput) -> str:
        return await self._hold("complete", lambda: ForecastActivities.complete(self, arg))

    @activity.defn(name="forecasting.publish")
    async def publish(self, arg: RunInput) -> bool:
        return await self._hold("publish", lambda: ForecastActivities.publish(self, arg))

    @activity.defn(name="forecasting.end")
    async def end(self, arg: EndInput) -> str:
        return await self._hold("end", lambda: ForecastActivities.end(self, arg))


def held(at: str, *, done: bool) -> type[Held]:
    return type("HeldStep", (Held,), {"step": at, "after": done})


async def heard_of_it(run: WorkflowHandle[Any, Any]) -> None:
    """Returns once the workflow has worked on its cancellation."""
    while True:
        events = [event.event_type async for event in run.fetch_history_events()]
        if EventType.EVENT_TYPE_WORKFLOW_EXECUTION_CANCEL_REQUESTED in events:
            asked = events.index(EventType.EVENT_TYPE_WORKFLOW_EXECUTION_CANCEL_REQUESTED)
            if EventType.EVENT_TYPE_WORKFLOW_TASK_COMPLETED in events[asked:]:
                return
        await asyncio.sleep(0.1)


async def cancelled_at_the_step(
    client: Client,
    queue: str,
    made: Held,
    work: UnitOfWork,
    acme: TenantContext,
    plan: RunManifest,
    *,
    release_first: bool = False,
) -> tuple[uuid.UUID, bool | None]:
    """A run cancelled while its step is held, and what its workflow returned; None when it ended without a result. The
    step goes on once the workflow has ended, or with `release_first` while it waits."""
    run_id = uuid.uuid4()
    run = handle_of(client, acme, run_id)
    await start(client, queue, work, acme, plan, run_id)
    await asyncio.wait_for(made.reached.wait(), 60)
    await forecasting.cancel_forecast_run(client, acme, run_id)
    if release_first:
        await asyncio.wait_for(heard_of_it(run), 30)
        made.release.set()
    try:
        published = await asyncio.wait_for(run.result(), 60)
    except WorkflowFailureError:
        published = None
    made.release.set()
    await asyncio.wait_for(made.left.wait(), 30)
    replayer = Replayer(workflows=list(forecasting.WORKFLOWS), data_converter=client.data_converter)
    await replayer.replay_workflow(await run.fetch_history())  # a worker that takes it over decides the same
    return run_id, published


@pytest.mark.parametrize("step", ["complete", "publish"])
def test_a_run_that_completed_first_is_published(migrated: str, tenants: list[TenantContext], step: str) -> None:
    """Cancelled after the completion was committed and before the workflow knew, and while it is published."""

    async def scenario(
        client: Any, queue: str, made: Any, work: UnitOfWork, acme: TenantContext, snapshot: Any
    ) -> None:  # noqa: ANN401
        run_id, published = await cancelled_at_the_step(
            client, queue, made, work, acme, manifest(snapshot.id), release_first=step == "publish"
        )
        assert published is True
        assert (await forecasting.get_run(work, acme, run_id)).status == "completed"
        assert (await forecasting.published_run(work, acme, "default")).id == run_id  # type: ignore[union-attr]

    with_worker(tenants, held(step, done=step == "complete"), scenario)


def test_a_run_cancelled_first_does_not_complete(migrated: str, tenants: list[TenantContext]) -> None:
    """The step that completes it goes on after the cancellation was marked."""

    async def scenario(
        client: Any, queue: str, made: Any, work: UnitOfWork, acme: TenantContext, snapshot: Any
    ) -> None:  # noqa: ANN401
        run_id, published = await cancelled_at_the_step(client, queue, made, work, acme, manifest(snapshot.id))
        assert published is None
        assert (await forecasting.get_run(work, acme, run_id)).status == "cancelled"
        assert await forecasting.published_run(work, acme, "default") is None
        assert await places_taken(acme) == 0

    with_worker(tenants, held("complete", done=False), scenario)


@pytest.mark.parametrize("registered", [True, False])
def test_a_run_cancelled_while_it_registers_holds_no_place(
    migrated: str, tenants: list[TenantContext], registered: bool
) -> None:
    async def scenario(
        client: Any, queue: str, made: Any, work: UnitOfWork, acme: TenantContext, snapshot: Any
    ) -> None:  # noqa: ANN401
        run_id, published = await cancelled_at_the_step(client, queue, made, work, acme, manifest(snapshot.id))
        assert published is None
        if registered:
            assert (await forecasting.get_run(work, acme, run_id)).status == "cancelled"
        else:
            with pytest.raises(RunNotFound):  # the step that was late registered nothing
                await forecasting.get_run(work, acme, run_id)
        assert await places_taken(acme) == 0

    with_worker(tenants, held("register", done=registered), scenario)


def test_the_end_of_a_run_waits_for_its_registration(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    """In the database: without the lock, the end finds no run while the registration has not committed."""

    async def scenario(w: World) -> None:
        run_id = await w.ask()
        ending: list[asyncio.Task[RunStatus]] = []
        insert = runs_table.insert_run

        async def insert_then_cancel(*arguments: Any) -> bool:  # noqa: ANN401
            inserted = await insert(*arguments)
            ending.append(asyncio.create_task(runs.end_run(w.worker, w.acme, run_id, RunStatus.CANCELLED, actor=ACTOR)))
            await asyncio.sleep(0.3)
            assert not ending[0].done()
            return inserted

        monkeypatch.setattr(runs_table, "insert_run", insert_then_cancel)
        await w.register(run_id)
        assert await asyncio.wait_for(ending[0], 10) is RunStatus.CANCELLED
        await w.ask()  # its place is free

        unregistered = uuid.uuid4()
        with pytest.raises(RunNotFound):
            await runs.end_run(w.worker, w.acme, unregistered, RunStatus.CANCELLED, actor=ACTOR)
        with pytest.raises(RunNotRunning):
            await w.register(unregistered)

    world(tenants, scenario)


def test_a_cancellation_does_not_stop_a_failed_run_from_being_marked(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(
        client: Any, queue: str, made: Any, work: UnitOfWork, acme: TenantContext, snapshot: Any
    ) -> None:  # noqa: ANN401
        short = manifest(snapshot.id, settings=replace(RUN_SETTINGS, window=2 * SETTINGS.horizon))  # cannot make a run
        run_id, published = await cancelled_at_the_step(client, queue, made, work, acme, short, release_first=True)
        assert published is None
        run = await forecasting.get_run(work, acme, run_id)
        assert (run.status, run.error_code) == ("failed", "history_too_short")

    with_worker(tenants, held("end", done=False), scenario)


def test_a_run_cancelled_before_any_worker_takes_it_never_begins(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(w: World) -> None:
        queue, run_id = f"test-cancel-{uuid.uuid4().hex[:8]}", uuid.uuid4()
        client = await connect(load_settings())
        await start(client, queue, w.worker, w.acme, manifest(w.snapshot.id), run_id)
        assert await places_taken(w.acme) == 1

        async def cancel(context: TenantContext, run: uuid.UUID) -> None:
            await forecasting.cancel_forecast_run(client, context, run)

        async with w.api.transaction(w.acme) as connection:
            await cancel_run(connection, cancel, w.acme, run_id, actor=ACTOR)
        made = ForecastActivities(w.worker, w.storage, "test")
        async with Worker(
            client,
            task_queue=queue,
            workflows=list(forecasting.WORKFLOWS),
            activities=[made.register, made.end],
            interceptors=[TenantGrantInterceptor(grants(), GrantRuns.in_postgres(w.worker))],
        ):
            with pytest.raises(WorkflowFailureError):
                await asyncio.wait_for(handle_of(client, w.acme, run_id).result(), 60)
        with pytest.raises(RunNotFound):
            await forecasting.get_run(w.worker, w.acme, run_id)
        assert await places_taken(w.acme) == 0
        with pytest.raises(RunNotRunning):
            async with w.api.transaction(w.acme) as connection:
                await cancel_run(connection, cancel, w.acme, run_id, actor=ACTOR)

    world(tenants, scenario)
