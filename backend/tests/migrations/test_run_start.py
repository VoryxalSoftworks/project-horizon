"""`POST /v1/forecast-runs` (#152): who may start a run, what it refuses before anything starts, and a retried start
with the same Idempotency-Key that returns the same run. The workflow itself runs in test_workflow.py."""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import replace
from typing import Any

import pytest
from local_database import connect_as
from test_backtest_runs import WEEKS, history, week
from test_demand_snapshots import committed
from test_forecast_runs import AS_OF, HORIZON, RUN_SETTINGS, manifest, released
from test_ingestion import SD2_MAPPING as MAPPING
from test_ingestion import new_tenant, runtime
from test_inventory_snapshots import body as balances
from test_inventory_snapshots import committed as committed_inventory
from test_upload_routes import VIEWER, Api, ingested, uploaded, with_api
from workflow import BACKTEST, as_of_after

from horizon.core.db_roles import ADMIN, API, WORKER
from horizon.core.http.pagination import PageParams
from horizon.core.tenancy import TenantContext
from horizon.modules.audit import api as audit
from horizon.modules.forecasting.application.comparison import with_previous_run
from horizon.modules.forecasting.domain.runs import Pin, RunRequest, Stability
from horizon.modules.forecasting.http import router

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]


@pytest.fixture(autouse=True)
def many_places(monkeypatch: pytest.MonkeyPatch) -> None:
    """No worker ends the runs that these tests start; test_run_caps.py is about the cap."""
    monkeypatch.setenv("HORIZON_LIMITS_RUN_CONCURRENCY", "100")


def body(snapshot_id: str, sd2: bytes, **changes: Any) -> dict[str, Any]:  # noqa: ANN401
    return {
        "snapshot_id": snapshot_id,
        "as_of": as_of_after(sd2).isoformat(),
        "horizon": 4,
        "window": 104,
        "backtest": BACKTEST,
        **changes,
    }


async def snapshot_of(api: Api, tenant: TenantContext, sd2: bytes) -> str:
    upload = await uploaded(api, tenant, sd2)
    batch = await ingested(api, tenant, upload["id"], MAPPING)
    assert batch["status"] == "committed", batch
    return str(batch["snapshot_id"])


def test_a_planner_starts_a_run_once_per_idempotency_key(
    migrated: str, sd2: bytes, tenants: list[TenantContext]
) -> None:
    async def scenario(api: Api) -> tuple[list[Any], Any]:
        acme = await new_tenant(tenants, "acme")
        snapshot = await snapshot_of(api, acme, sd2)
        headers = {**api.caller(acme), "Idempotency-Key": "run-1"}
        answers = [await api.http.post("/v1/forecast-runs", json=body(snapshot, sd2), headers=headers) for _ in "12"]
        async with runtime(API) as (work, _):
            events, _ = await audit.list_events(
                work, acme, audit.EventFilter(action="forecast_run.requested"), PageParams(10, None)
            )
        return answers, events

    (first, again), events = with_api(scenario)

    assert first.status_code == 202, first.text
    run_id = first.json()["id"]
    assert first.headers["location"] == f"/v1/forecast-runs/{run_id}"
    assert (again.status_code, again.json()["id"], again.headers["idempotent-replayed"]) == (202, run_id, "true")
    assert [(event.action, event.target_id) for event in events] == [("forecast_run.requested", run_id)]


def test_a_start_is_recorded_while_requests_hold_the_whole_pool(
    migrated: str,
    sd2: bytes,
    tenants: list[TenantContext],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The request holds a connection while it starts the run: the record must not wait for another of that pool."""
    monkeypatch.setenv("HORIZON_PG_POOL_SIZE", "1")
    monkeypatch.setenv("HORIZON_PG_POOL_MAX_OVERFLOW", "0")

    async def scenario(api: Api) -> Any:  # noqa: ANN401
        # The app replaces the root logger's handlers, caplog's too.
        monkeypatch.setattr(logging.getLogger("horizon.workflows.grants"), "handlers", [caplog.handler])
        acme = await new_tenant(tenants, "acme")
        snapshot = await snapshot_of(api, acme, sd2)
        return await api.http.post("/v1/forecast-runs", json=body(snapshot, sd2), headers=api.caller(acme))

    assert with_api(scenario).status_code == 202
    assert "the started run was not recorded" not in caplog.text


def test_a_viewer_cannot_start_a_run(migrated: str, sd2: bytes, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api) -> Any:  # noqa: ANN401
        acme = await new_tenant(tenants, "acme")
        return await api.http.post(
            "/v1/forecast-runs", json=body(str(uuid.uuid4()), sd2), headers=api.caller(acme, VIEWER)
        )

    assert with_api(scenario).status_code == 403


def test_a_run_of_a_snapshot_the_tenant_lacks_or_bad_settings_never_starts(
    migrated: str, sd2: bytes, tenants: list[TenantContext]
) -> None:
    async def scenario(api: Api) -> list[Any]:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        snapshot = await snapshot_of(api, acme, sd2)
        post = api.http.post
        return [
            await post("/v1/forecast-runs", json=body(snapshot, sd2), headers=api.caller(globex)),
            await post("/v1/forecast-runs", json=body(str(uuid.uuid4()), sd2), headers=api.caller(acme)),
            await post(
                "/v1/forecast-runs",
                json=body(snapshot, sd2, backtest={**BACKTEST, "decision_lag": [3, 9]}),
                headers=api.caller(acme),
            ),
            await post("/v1/forecast-runs", json=body(snapshot, sd2, scope="Not A Scope"), headers=api.caller(acme)),
            # Each value is good alone; together they can never make a run (#434).
            await post("/v1/forecast-runs", json=body(snapshot, sd2, window=16), headers=api.caller(acme)),
            await post("/v1/forecast-runs", json=body(snapshot, sd2, as_of="2001-01-01"), headers=api.caller(acme)),
        ]

    other_tenant, missing, lags, scope, window, before = with_api(scenario)

    assert (other_tenant.status_code, other_tenant.json()["code"]) == (404, "demand_snapshot_not_found")
    assert missing.status_code == 404
    assert lags.status_code == 422 and scope.status_code == 422
    for refused in (window, before):
        assert (refused.status_code, refused.json()["code"]) == (422, "invalid_run_request"), refused.text


def test_a_run_may_name_an_inventory_snapshot_of_its_own_tenant(
    migrated: str, sd2: bytes, tenants: list[TenantContext]
) -> None:
    async def scenario(api: Api) -> tuple[str, list[Any]]:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        snapshot = await snapshot_of(api, acme, sd2)
        mine, theirs = [await committed_inventory(t, balances(("A", "2026-01-05", 0))) for t in (acme, globex)]
        answers = [
            await api.http.post("/v1/forecast-runs", json=body(snapshot, sd2, **asked), headers=api.caller(acme))
            for asked in (
                {"inventory_snapshot_id": str(mine.id)},
                {},
                {"inventory_snapshot_id": str(theirs.id)},
                {"inventory_snapshot_id": snapshot},  # a demand snapshot
            )
        ]
        return str(mine.id), answers

    inventory, (given, without, other_tenant, demand) = with_api(scenario)

    assert (given.status_code, given.json()["inventory_snapshot_id"]) == (202, inventory)
    assert (without.status_code, without.json()["inventory_snapshot_id"]) == (202, None)
    for refused in (other_tenant, demand):
        assert (refused.status_code, refused.json()["code"]) == (404, "inventory_snapshot_not_found")


def test_an_expired_key_reused_for_other_settings_starts_another_run(
    migrated: str, sd2: bytes, tenants: list[TenantContext]
) -> None:
    async def scenario(api: Api) -> list[Any]:
        acme = await new_tenant(tenants, "acme")
        snapshot = await snapshot_of(api, acme, sd2)
        headers = {**api.caller(acme), "Idempotency-Key": "run-1"}
        answers = []
        for settings in ({}, {}, {"horizon": 8}):
            answers.append(
                await api.http.post("/v1/forecast-runs", json=body(snapshot, sd2, **settings), headers=headers)
            )
            admin = await connect_as(ADMIN, migrated)
            try:  # the key's 24 hours have passed
                await admin.execute("UPDATE platform.idempotency_keys SET created_at = '-infinity'")
            finally:
                await admin.close()
        return answers

    first, again, other = with_api(scenario)

    assert first.status_code == again.status_code == other.status_code == 202
    assert again.json()["id"] == first.json()["id"]  # the same settings: the same run, never a second one
    assert other.json()["id"] != first.json()["id"] and other.json()["horizon"] == 8


def test_pins_are_kept_by_the_next_run_until_removed(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[RunRequest] = []

    async def start(*args: Any, **_: Any) -> uuid.UUID:  # noqa: ANN401
        *_before, request, place = args
        asked.append(request)
        run_id: uuid.UUID = place.run_id
        return run_id

    monkeypatch.setattr(router, "start_forecast_run", start)
    pins = (Pin(model="ets", item_code="A"), Pin(model="seasonal_naive", item_code="B"))

    async def scenario(api: Api) -> tuple[str, list[int], Any]:
        acme = await new_tenant(tenants, "acme")
        snapshot = await committed(acme, history())
        settings = replace(RUN_SETTINGS, pins=pins)
        async with runtime(WORKER) as (work, storage):
            published = await released(work, storage, acme, manifest(snapshot.id, settings=settings))
        backtest = {"horizon": 4, "step": 4, "decision_lag": [2, 3], "origins": 3}
        fields = {"snapshot_id": str(snapshot.id), "as_of": AS_OF.isoformat(), "horizon": 4, "window": 30}
        codes = []
        for change in (
            {},
            {"pins": []},
            {"pins": [{"model": "tsb", "item_code": "C"}]},
            {"scope": "other"},
            {"as_of": "2026-06-01"},  # before the published run, which has seen the holdout
        ):
            sent = {**fields, "backtest": backtest, **change}
            codes.append((await api.http.post("/v1/forecast-runs", json=sent, headers=api.caller(acme))).status_code)
        by_location = {**fields, "backtest": backtest, "pins": [{"model": "ets", "location_code": "1"}]}
        refused = await api.http.post("/v1/forecast-runs", json=by_location, headers=api.caller(acme))
        assert (refused.status_code, refused.json()["code"]) == (422, "invalid_run_request")  # not in this data
        chronos = [{"model": "chronos_bolt_small", "item_code": "A"}]
        long = {**fields, "backtest": backtest, "horizon": 65, "pins": chronos}  # past the model's one pass (#298)
        refused = await api.http.post("/v1/forecast-runs", json=long, headers=api.caller(acme))
        assert (refused.status_code, refused.json()["code"]) == (422, "invalid_run_request")
        shown = await api.http.get(f"/v1/forecast-runs/{published}", headers=api.caller(acme))
        return str(published), codes, shown.json()

    published, codes, shown = with_api(scenario)

    assert codes == [202] * 5
    assert [request.pins for request in asked] == [pins, (), (Pin(model="tsb", item_code="C"),), None, pins]
    previous = [None if r.previous_run_id is None else str(r.previous_run_id) for r in asked]
    assert previous == [published, published, published, None, None]
    assert [(pin["model"], pin["item_code"], pin["location_code"]) for pin in shown["pins"]] == [
        ("ets", "A", None),
        ("seasonal_naive", "B", None),
    ]
    assert shown["compared_run_id"] is None


@pytest.mark.parametrize("pin", [{"model": "arima", "item_code": "A"}, {"model": "ets"}, {"item_code": "A"}])
def test_an_unknown_model_cannot_be_pinned(migrated: str, tenants: list[TenantContext], pin: dict[str, str]) -> None:
    async def scenario(api: Api) -> Any:  # noqa: ANN401
        acme = await new_tenant(tenants, "acme")
        sent = {
            "snapshot_id": str(uuid.uuid4()),
            "as_of": "2026-08-03",
            "horizon": 4,
            "window": 30,
            "backtest": BACKTEST,
            "pins": [pin],
        }
        return await api.http.post("/v1/forecast-runs", json=sent, headers=api.caller(acme))

    assert with_api(scenario).status_code == 422


def test_a_registered_run_asked_for_again_keeps_what_it_is_compared_with(
    migrated: str, tenants: list[TenantContext]
) -> None:
    """An Idempotency-Key that has expired names the same run, which may be the published one by then."""

    async def scenario() -> tuple[RunRequest, uuid.UUID]:
        acme = await new_tenant(tenants, "acme")
        snapshot = await committed(acme, history())
        async with runtime(WORKER) as (work, storage):
            first = await released(work, storage, acme, manifest(snapshot.id, as_of=week(WEEKS - 1)))
            settings = replace(RUN_SETTINGS, stability=Stability(first), pins=(Pin(model="ets", item_code="A"),))
            run_id = await released(work, storage, acme, manifest(snapshot.id, settings=settings))
            request = RunRequest(
                scope="default",
                snapshot_id=snapshot.id,
                as_of=AS_OF,
                horizon=HORIZON,
                window=WEEKS,
                backtest_horizon=4,
                step=4,
                decision_lag=(2, 3),
                origins=3,
            )
            return await with_previous_run(work, acme, request, run_id), first

    again, first = asyncio.run(scenario())
    assert (again.previous_run_id, again.pins) == (first, (Pin(model="ets", item_code="A"),))
