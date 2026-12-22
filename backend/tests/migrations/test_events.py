"""A tenant's events over HTTP (issue #98), on a migrated throwaway database and the local stack: record, list,
delete, the roles, idempotency, the limits, unknown locations, tenant isolation, and the events a run reads at
its as-of date. The location's state and municipality are stored with master data and read back for the run.
Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import pyarrow as pa
import pytest
from sqlalchemy import text
from test_ingestion import ACTOR, new_tenant, runtime
from test_upload_routes import VIEWER, Api, HeaderIdentity

from horizon.core.db_roles import API, WORKER
from horizon.core.settings import load_settings
from horizon.core.tenancy import TenantContext
from horizon.entrypoints.api import create_app
from horizon.modules.catalog import api as catalog
from horizon.modules.forecasting.domain import events as domain
from horizon.modules.forecasting.infrastructure import events_table

pytestmark = pytest.mark.integration

PLANNER = ("demand-planner",)
SENTINEL = "SENTINEL-EVENT-NAME-4711"
LOCATIONS = pa.table(
    {
        "location_code": ["L1", "L2", "L3"],
        "name": ["Loja 1", "Loja 2", "CD"],
        "location_type": ["store", "store", "dc"],
        "state": ["SP", "RS", None],
        "municipality_code": ["3550308", None, None],
    }
)


def event(**changes: Any) -> dict[str, Any]:  # noqa: ANN401
    return {
        "kind": "promotion",
        "name": SENTINEL,
        "starts_on": "2026-11-23",
        "ends_on": "2026-11-29",
        "location_codes": ["L1"],
        **changes,
    }


def with_events(
    tenants: list[TenantContext], scenario: Callable[[Api, TenantContext, TenantContext], Awaitable[Any]]
) -> Any:  # noqa: ANN401
    """The real app, and two tenants: acme with locations in master data, other with none."""

    async def run() -> Any:  # noqa: ANN401
        acme, other = await new_tenant(tenants, "acme"), await new_tenant(tenants, "other")
        async with runtime(WORKER) as (work, _):
            await catalog.load_master_data(work, acme, {"locations": LOCATIONS}, actor=ACTOR)
        app = create_app(load_settings())
        app.add_middleware(HeaderIdentity)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api") as http,
        ):
            return await scenario(Api(http, app), acme, other)

    return asyncio.run(run())


def test_an_event_is_recorded_listed_and_deleted(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api, acme: TenantContext, _: TenantContext) -> None:
        me = api.caller(acme, PLANNER)
        created = await api.http.post("/v1/events", json=event(), headers=me)
        assert created.status_code == 201, created.text
        body = created.json()
        assert created.headers["location"] == f"/v1/events/{body['id']}"
        assert (body["kind"], body["location_codes"], body["starts_on"]) == ("promotion", ["L1"], "2026-11-23")
        everywhere = await api.http.post(
            "/v1/events",
            json=event(kind="closure", location_codes=[], starts_on="2026-12-24", ends_on="2026-12-24"),
            headers=me,
        )
        assert everywhere.status_code == 201, everywhere.text

        listed = (await api.http.get("/v1/events", headers=api.caller(acme, VIEWER))).json()
        assert [item["id"] for item in listed["items"]] == [body["id"], everywhere.json()["id"]]
        december = (await api.http.get("/v1/events?from=2026-12-01", headers=me)).json()
        assert [item["kind"] for item in december["items"]] == ["closure"]
        paged = (await api.http.get("/v1/events?limit=1", headers=me)).json()
        assert len(paged["items"]) == 1 and paged["next_cursor"]

        assert (await api.http.get(f"/v1/events/{body['id']}", headers=me)).json()["name"] == SENTINEL
        both = [api.http.delete(f"/v1/events/{body['id']}", headers=me) for _ in range(2)]
        for deleted in await asyncio.gather(*both):  # two at once: both succeed, one deletes and audits
            assert deleted.status_code == 204, deleted.text
        listed = (await api.http.get("/v1/events", headers=me)).json()
        assert [item["kind"] for item in listed["items"]] == ["closure"]

        async with runtime(API) as (work, _), work.transaction(acme) as connection:
            actions = (
                await connection.execute(
                    text(
                        "SELECT action, details::text FROM audit.events"
                        " WHERE action LIKE 'event.%' ORDER BY occurred_at"
                    )
                )
            ).all()
        assert [action for action, _ in actions] == ["event.recorded", "event.recorded", "event.deleted"]
        assert all(SENTINEL not in (details or "") for _, details in actions)  # the name never reaches the log

    with_events(tenants, scenario)


def test_another_tenant_neither_reads_nor_deletes_the_events(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api, acme: TenantContext, other: TenantContext) -> None:
        created = (await api.http.post("/v1/events", json=event(), headers=api.caller(acme, PLANNER))).json()
        them = api.caller(other, PLANNER)
        assert (await api.http.get(f"/v1/events/{created['id']}", headers=them)).status_code == 404
        assert (await api.http.delete(f"/v1/events/{created['id']}", headers=them)).status_code == 404
        assert (await api.http.get("/v1/events", headers=them)).json()["items"] == []
        # other has no location L1: its own event naming it is refused.
        refused = await api.http.post("/v1/events", json=event(), headers=them)
        assert (refused.status_code, refused.json()["code"]) == (422, "unknown_locations")
        # Below the API, RLS: other's transaction sees no row of acme's, even by id.
        async with runtime(API) as (work, _), work.transaction(other) as connection:
            assert await events_table.get_event(connection, uuid.UUID(created["id"])) is None
            count = (await connection.execute(text("SELECT count(*) FROM forecasting.events"))).scalar_one()
        assert count == 0
        assert (await api.http.get(f"/v1/events/{created['id']}", headers=api.caller(acme, VIEWER))).status_code == 200

    with_events(tenants, scenario)


def test_recording_needs_a_planner_role_and_reading_any_role(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api, acme: TenantContext, _: TenantContext) -> None:
        viewer = api.caller(acme, VIEWER)
        assert (await api.http.post("/v1/events", json=event(), headers=viewer)).status_code == 403
        created = (
            await api.http.post("/v1/events", json=event(), headers=api.caller(acme, ("planning-admin",)))
        ).json()
        assert (await api.http.delete(f"/v1/events/{created['id']}", headers=viewer)).status_code == 403
        assert (await api.http.get("/v1/events", headers=viewer)).status_code == 200

    with_events(tenants, scenario)


def test_a_repeated_request_with_the_same_key_records_one_event(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api, acme: TenantContext, _: TenantContext) -> None:
        headers = {**api.caller(acme, PLANNER), "Idempotency-Key": "event-1"}
        first = await api.http.post("/v1/events", json=event(), headers=headers)
        again = await api.http.post("/v1/events", json=event(), headers=headers)
        assert (first.status_code, again.status_code) == (201, 201)
        assert again.json()["id"] == first.json()["id"] and again.headers["idempotent-replayed"] == "true"
        assert len((await api.http.get("/v1/events", headers=headers)).json()["items"]) == 1

    with_events(tenants, scenario)


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"ends_on": "2026-11-22"}, "invalid_event"),
        ({"ends_on": "2027-11-25"}, "invalid_event"),  # more than 366 days after the first
        ({"name": "   "}, "invalid_event"),
        ({"location_codes": ["L1", "L1"]}, "invalid_event"),
        ({"location_codes": ["L1", "NOPE"]}, "unknown_locations"),
        ({"kind": "sale"}, "validation_failed"),
    ],
)
def test_an_event_that_breaks_a_rule_is_refused(
    migrated: str, tenants: list[TenantContext], changes: dict[str, Any], code: str
) -> None:
    async def scenario(api: Api, acme: TenantContext, _: TenantContext) -> None:
        refused = await api.http.post("/v1/events", json=event(**changes), headers=api.caller(acme, PLANNER))
        assert refused.status_code == 422, refused.text
        assert refused.json()["code"] == code
        assert SENTINEL not in refused.text

    with_events(tenants, scenario)


def test_a_tenant_has_at_most_the_limit_of_active_events(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    from horizon.modules.forecasting.application import events as service

    monkeypatch.setattr(service, "MAX_ACTIVE", 2)

    async def scenario(api: Api, acme: TenantContext, _: TenantContext) -> None:
        me = api.caller(acme, PLANNER)
        ids = [(await api.http.post("/v1/events", json=event(), headers=me)).json()["id"] for _ in range(2)]
        refused = await api.http.post("/v1/events", json=event(), headers=me)
        assert (refused.status_code, refused.json()["code"]) == (409, "too_many_events")
        await api.http.delete(f"/v1/events/{ids[0]}", headers=me)
        assert (await api.http.post("/v1/events", json=event(), headers=me)).status_code == 201

    with_events(tenants, scenario)


def test_a_run_reads_the_events_known_at_its_as_of_date(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api, acme: TenantContext, _: TenantContext) -> tuple[set[str], set[str], dict[str, Any]]:
        me = api.caller(acme, PLANNER)
        await api.http.post("/v1/events", json=event(name="kept"), headers=me)
        deleted = (await api.http.post("/v1/events", json=event(name="deleted later"), headers=me)).json()
        cut = datetime.now(UTC)
        await asyncio.sleep(0.01)
        await api.http.delete(f"/v1/events/{deleted['id']}", headers=me)
        late = (await api.http.post("/v1/events", json=event(name="late"), headers=me)).json()
        outside = (
            await api.http.post("/v1/events", json=event(starts_on="2020-01-01", ends_on="2020-01-02"), headers=me)
        ).json()
        async with runtime(WORKER) as (work, _), work.transaction(acme) as connection:
            then = await events_table.events_known_at(connection, cut, date(2026, 1, 1), date(2026, 12, 31))
            now = await events_table.events_known_at(
                connection, datetime.now(UTC) + timedelta(seconds=1), date(2026, 1, 1), date(2026, 12, 31)
            )
        async with runtime(WORKER) as (work, _):
            places = await catalog.read_location_places(work, acme)
        del late, outside
        return {e.name for e in then}, {e.name for e in now}, places

    then, now, places = with_events(tenants, scenario)
    assert then == {"kept", "deleted later"}  # deleted after the cut: the run at the cut saw it
    assert now == {"kept", "late"}
    assert places == {"L1": ("SP", "3550308"), "L2": ("RS", None)}


def test_the_table_refuses_what_the_rules_refuse(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> list[str]:
        acme = await new_tenant(tenants, "acme")
        refused: list[str] = []
        insert = (
            "INSERT INTO forecasting.events (tenant_id, id, kind, name, starts_on, ends_on)"
            " VALUES (:t, :i, '{kind}', 'x', '{first}', '{last}')"
        )
        statements = {
            "kind": insert.format(kind="sale", first="2026-01-01", last="2026-01-01"),
            "order": insert.format(kind="other", first="2026-01-02", last="2026-01-01"),
            "length": insert.format(kind="other", first="2026-01-01", last="2027-01-03"),
            "change": "UPDATE forecasting.events SET name = 'y'",
        }
        for name, statement in statements.items():
            async with runtime(API) as (work, _):
                try:
                    async with work.transaction(acme) as connection:
                        await connection.execute(text(statement), {"t": acme.tenant_id, "i": uuid.uuid4()})
                except Exception:  # noqa: BLE001 - any refusal of the database
                    refused.append(name)
        return refused

    assert asyncio.run(scenario()) == ["kind", "order", "length", "change"]
    assert domain.MAX_DAYS == 367
