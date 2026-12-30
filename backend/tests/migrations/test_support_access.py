"""Support access from the request to the end (issue #551, ADR-0034): the console and the customers' API together, each
as its own database role, on a migrated throwaway database. What the database refuses by itself is in
test_support_isolation.py.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import httpx
import pytest
from alembic import command
from console_support import ADMIN_ID, console, work_as
from local_database import Connect
from sqlalchemy import text
from support_attacks import rows_of, shift
from test_ingestion import new_tenant
from test_me import signed_in
from test_migrations import alembic_config
from test_notifications import World, in_world
from test_sso_reminders import member, told
from test_user_locale import with_api

from horizon.core.db_roles import ADMIN, API, CONSOLE, WORKER
from horizon.core.http.pagination import PageParams
from horizon.core.schedules import run_due
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.outbox_dispatch import deliver_event
from horizon.entrypoints.scheduler import WHILE_CLOSED, starters
from horizon.modules.audit import api as audit
from horizon.modules.notifications import api as notifications
from horizon.modules.tenancy import api as tenancy
from horizon.modules.tenancy.application.support_access import answer
from horizon.modules.tenancy.domain.support_access import FIRST_LIST, LIST_VERSION, SINCE
from horizon_console import support_reads

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

REASON = "The forecast of December failed and the customer asked why"
FIRST_LOOKS = ("forecast-runs", "data-loads")  # of the first list, which #551 made
LATER_LOOKS = (
    *("plan-versions", "forecast-schedules", "settings", "agents", "source-mappings"),
    *(f"source-mappings/{uuid4()}/versions", "webhooks", "webhook-deliveries"),
)
LOOKS = FIRST_LOOKS + LATER_LOOKS


@dataclass
class Case:
    """Acme, its admin Ana at the customers' API, and two platform admins at the console."""

    api: httpx.AsyncClient
    ada: httpx.AsyncClient
    bob: httpx.AsyncClient
    acme: TenantContext
    connect: Connect
    database: str

    @property
    def path(self) -> str:
        return f"/tenants/{self.acme.tenant_id}/support-accesses"

    async def ask(self, hours: int = 2, who: httpx.AsyncClient | None = None) -> httpx.Response:
        return await (who or self.ada).post(self.path, json={"reason": REASON, "hours": hours})

    async def asked(self, hours: int = 2) -> str:
        answer = await self.ask(hours)
        assert answer.status_code == 201, answer.text
        return str(answer.json()["id"])

    async def tenant(
        self,
        method: str,
        path: str = "",
        *roles: str,
        context: TenantContext | None = None,
        body: dict[str, object] | None = None,
    ) -> httpx.Response:
        me = signed_in(context or self.acme, "user-ana", "Ana", *(roles or ("tenant-admin",)))
        return await self.api.request(method, f"/v1/support-accesses{path}", headers=me, json=body)

    async def opened(self, hours: int = 2, list_version: int = LIST_VERSION) -> str:
        access = await self.asked(hours)
        answer = await self.tenant("POST", f"/{access}:approve", body={"list_version": list_version})
        assert answer.status_code == 200, answer.text
        return access

    async def look(self, access: str, what: str = "forecast-runs", who: httpx.AsyncClient | None = None) -> int:
        return (await (who or self.ada).get(f"{self.path}/{access}/{what}")).status_code

    async def shift(self, access: str, **by: float) -> None:
        await shift(self.connect, self.database, UUID(access), timedelta(**by))

    async def log(self, access: str) -> list[audit.Event]:
        """What acme's admins read of the access, the oldest first."""
        async with work_as(API) as work:
            events, _ = await audit.list_events(
                work, self.acme, audit.EventFilter(target_id=access), PageParams(limit=100, cursor=None)
            )
        return events[::-1]

    async def tick(self) -> None:
        """The scheduler, as it registers its work: it starts no workflow for this kind."""
        async with work_as(API) as work:
            kinds = starters(work, cast(Any, None), cast(Any, None))
            only = {tenancy.SUPPORT_KIND: kinds[tenancy.SUPPORT_KIND]}
            assert (await run_due(work.engine, only, while_closed=WHILE_CLOSED)).failed == 0


def with_case(
    migrated: str, connect: Connect, tenants: list[TenantContext], scenario: Callable[[Case], Awaitable[None]]
) -> None:
    async def run(api: httpx.AsyncClient) -> None:
        acme = await new_tenant(tenants, "acme")
        async with console() as ada, console("bob-of-the-platform") as bob:
            await scenario(Case(api, ada, bob, acme, connect, migrated))

    with_api(run)


def test_a_request_opens_nothing(migrated: str, connect: Connect, tenants: list[TenantContext]) -> None:
    async def scenario(case: Case) -> None:
        access = await case.asked()
        seen = (await case.ada.get(f"{case.path}/{access}")).json()
        assert (seen["state"], seen["reason"], seen["mine"], seen["ends_at"]) == ("waiting", REASON, True, None)
        assert {await case.look(access, what) for what in LOOKS} == {409}
        assert (await case.tenant("POST", f"/{access}:decline")).json()["state"] == "declined"
        assert {await case.look(access, what) for what in LOOKS} == {409}
        assert [event.action for event in await case.log(access)] == [
            "support_access.requested",
            "support_access.declined",
        ]

    with_case(migrated, connect, tenants, scenario)


@pytest.mark.parametrize(
    "body",
    [
        {"reason": "too short", "hours": 1},
        {"reason": "  short    ", "hours": 1},
        {"reason": "x" * 501, "hours": 1},
        {"reason": REASON + "\x00", "hours": 1},
        {"reason": REASON, "hours": 0},
        {"reason": REASON, "hours": 5},
        {"hours": 1},
        {"reason": REASON},
    ],
    ids=lambda body: f"{len(str(body.get('reason')))}-{body.get('hours')}",
)
def test_a_request_needs_a_reason_and_one_to_four_hours(
    migrated: str, connect: Connect, tenants: list[TenantContext], body: dict[str, object]
) -> None:
    async def scenario(case: Case) -> None:
        assert (await case.ada.post(case.path, json=body)).status_code == 422
        assert (await case.tenant("GET")).json()["items"] == []

    with_case(migrated, connect, tenants, scenario)


def test_an_approved_access_shows_runs_and_loads(migrated: str, connect: Connect, tenants: list[TenantContext]) -> None:
    async def scenario(case: Case) -> None:
        globex = await new_tenant(tenants, "globex")
        await rows_of(connect, migrated, case.acme.tenant_id, globex.tenant_id)
        access = await case.opened()
        base = f"{case.path}/{access}"

        runs = await case.ada.get(f"{base}/forecast-runs")
        assert runs.status_code == 200, runs.text
        assert runs.headers["cache-control"] == "no-store"
        [run] = runs.json()["items"]  # acme's, and not globex's
        assert (run["scope"], run["status"]) == ("default", "running")
        assert "configuration" not in run
        detail = await case.ada.get(f"{base}/forecast-runs/{run['id']}")
        assert detail.json() == run | {"configuration": {}}
        [load] = (await case.ada.get(f"{base}/data-loads")).json()["items"]
        assert (load["filename"], load["status"], load["batch_id"]) == ("vendas.csv", "awaiting_file", None)
        admin = await connect(ADMIN, migrated)
        try:
            query = "SELECT batch_id FROM ingestion.dq_reports WHERE tenant_id = $1"
            batch, other = [await admin.fetchval(query, each) for each in (case.acme.tenant_id, globex.tenant_id)]
        finally:
            await admin.close()
        assert (await case.ada.get(f"{base}/quality-reports/{batch}")).json()["findings"] == []
        for missing in (f"quality-reports/{other}", f"forecast-runs/{uuid4()}"):
            answer = await case.ada.get(f"{base}/{missing}")
            assert (answer.status_code, answer.json()["code"]) == (404, "support_item_not_found")

        reads = [event.details for event in await case.log(access) if event.action == "support_access.read"]
        assert reads[:4] == [
            {"view": "forecast_runs"},
            {"view": "forecast_runs", "item": run["id"]},
            {"view": "data_loads"},
            {"view": "data_quality", "item": str(batch)},
        ]
        assert len(reads) == 6  # what was not found was looked for, too
        [listed] = (await case.tenant("GET")).json()["items"]
        assert (listed["state"], listed["reads"], listed["answered_by"]) == ("open", 6, "user-ana")

    with_case(migrated, connect, tenants, scenario)


async def _reads(case: Case, access: str) -> list[dict[str, Any]]:
    return [dict(event.details) for event in await case.log(access) if event.action == "support_access.read"]


def test_an_approved_access_shows_plans_schedules_and_settings(
    migrated: str, connect: Connect, tenants: list[TenantContext]
) -> None:
    async def scenario(case: Case) -> None:
        globex = await new_tenant(tenants, "globex")
        await rows_of(connect, migrated, case.acme.tenant_id, globex.tenant_id)
        access = await case.opened()
        base = f"{case.path}/{access}"

        answer = await case.ada.get(f"{base}/plan-versions")
        assert (answer.status_code, answer.headers["cache-control"]) == (200, "no-store"), answer.text
        [plan] = answer.json()["items"]  # acme's, and not globex's
        assert (plan["name"], plan["version"], plan["status"], plan["frozen_at"]) == (
            *("Plano de dezembro", 1, "draft"),
            None,
        )
        [schedule] = (await case.ada.get(f"{base}/forecast-schedules")).json()["items"]
        assert (schedule["scope"], schedule["at_time"], schedule["paused"]) == ("default", "06:00:00", False)
        settings = (await case.ada.get(f"{base}/settings")).json()
        assert settings["referential_integrity"] == "blocking"
        assert (settings["service_levels"], settings["lead_time_days"]) == (None, None)

        views = ["plan_versions", "forecast_schedules", "settings"]
        assert await _reads(case, access) == [{"view": view} for view in views]

    with_case(migrated, connect, tenants, scenario)


def test_an_approved_access_shows_connections_and_webhooks(
    migrated: str, connect: Connect, tenants: list[TenantContext]
) -> None:
    async def scenario(case: Case) -> None:
        globex = await new_tenant(tenants, "globex")
        await rows_of(connect, migrated, case.acme.tenant_id, globex.tenant_id)
        admin = await connect(ADMIN, migrated)
        try:
            await admin.execute("SET session_replication_role = replica")
            await admin.execute(  # three versions of acme's mapping
                "UPDATE ingestion.source_mapping_versions v SET mapping_id = m.id FROM ingestion.source_mappings m "
                "WHERE m.tenant_id = v.tenant_id"
            )
            await admin.execute(
                "INSERT INTO ingestion.source_mapping_versions (tenant_id, mapping_id, version, mapping, sha256) "
                "SELECT tenant_id, mapping_id, n, mapping, sha256 "
                "FROM ingestion.source_mapping_versions, generate_series(2, 3) n"
            )
            other = await admin.fetchval(
                "SELECT id FROM ingestion.source_mappings WHERE tenant_id = $1", globex.tenant_id
            )
        finally:
            await admin.close()
        access = await case.opened()
        base = f"{case.path}/{access}"

        [agent] = (await case.ada.get(f"{base}/agents")).json()["items"]
        assert (agent["name"], agent["status"]) == ("Fábrica 1", "active")
        [mapping] = (await case.ada.get(f"{base}/source-mappings")).json()["items"]
        assert (mapping["name"], mapping["status"], mapping["run_code"]) == ("Vendas", "draft", None)
        versions = f"{base}/source-mappings/{mapping['id']}/versions"
        first = (await case.ada.get(f"{versions}?limit=2")).json()
        rest = (await case.ada.get(f"{versions}?limit=2&cursor={first['next_cursor']}")).json()
        assert [each["version"] for each in (*first["items"], *rest["items"])] == [3, 2, 1]
        assert first["items"][0]["definition"]["filters"] == []
        assert (await case.ada.get(f"{base}/source-mappings/{other}/versions")).json()["items"] == []
        [webhook] = (await case.ada.get(f"{base}/webhooks")).json()["items"]
        assert (webhook["host"], webhook["events"]) == ("hooks.example.com", ["plan_version.published"])
        [delivery] = (await case.ada.get(f"{base}/webhook-deliveries")).json()["items"]
        assert (delivery["status"], delivery["attempts"]) == ("pending", 0)
        assert delivery["next_attempt_at"] is not None

        assert await _reads(case, access) == [
            {"view": "agents"},
            {"view": "source_mappings"},
            *[{"view": "source_mapping_versions", "item": mapping["id"]}] * 2,
            {"view": "source_mapping_versions", "item": str(other)},
            {"view": "webhooks"},
            {"view": "webhook_deliveries"},
        ]

    with_case(migrated, connect, tenants, scenario)


def test_settings_that_nobody_saved_are_empty(migrated: str, connect: Connect, tenants: list[TenantContext]) -> None:
    async def scenario(case: Case) -> None:
        access = await case.opened()
        answer = await case.ada.get(f"{case.path}/{access}/settings")
        assert answer.status_code == 200, answer.text
        assert set(answer.json().values()) == {None}

    with_case(migrated, connect, tenants, scenario)


def test_a_page_of_the_later_lists_has_at_most_50_rows(
    migrated: str, connect: Connect, tenants: list[TenantContext]
) -> None:
    async def scenario(case: Case) -> None:
        access = await case.opened()
        for what in LATER_LOOKS:
            if what != "settings":
                assert (await case.ada.get(f"{case.path}/{access}/{what}?limit=51")).status_code == 422
                assert (await case.ada.get(f"{case.path}/{access}/{what}?limit=50")).status_code == 200

    with_case(migrated, connect, tenants, scenario)


# ---- the list that an approval is for (issue #595) ----------------------------------------------------------- #


def test_an_approval_without_a_version_is_of_the_first_list(
    migrated: str, connect: Connect, tenants: list[TenantContext]
) -> None:
    """A tab that was open since before the change, or an older caller."""

    async def scenario(case: Case) -> None:
        for body in (None, {}):
            access = await case.asked()
            approved = await case.tenant("POST", f"/{access}:approve", body=body)
            assert (approved.status_code, approved.json()["list_version"]) == (200, FIRST_LIST)
            assert (await case.ada.get(f"{case.path}/{access}")).json()["list_version"] == FIRST_LIST
            assert {await case.look(access, what) for what in FIRST_LOOKS} == {200}
            assert {await case.look(access, what) for what in LATER_LOOKS} == {409}
            await case.ada.post(f"{case.path}/{access}:end")

    with_case(migrated, connect, tenants, scenario)


def test_a_request_that_waited_gets_the_list_of_its_approval(
    migrated: str, connect: Connect, tenants: list[TenantContext]
) -> None:
    async def scenario(case: Case) -> None:
        access = await case.asked()
        for read in (case.tenant("GET"), case.ada.get(case.path)):
            assert (await read).json()["items"][0]["list_version"] is None  # nothing is covered yet
        for unknown in (0, LIST_VERSION + 1):
            refused = await case.tenant("POST", f"/{access}:approve", body={"list_version": unknown})
            assert refused.status_code == 422
        approved = await case.tenant("POST", f"/{access}:approve", body={"list_version": LIST_VERSION})
        assert (approved.json()["state"], approved.json()["list_version"]) == ("open", LIST_VERSION)
        assert {await case.look(access, what) for what in LOOKS} == {200}

    with_case(migrated, connect, tenants, scenario)


def test_a_view_that_is_not_covered_is_not_recorded(
    migrated: str, connect: Connect, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(case: Case) -> None:
        await rows_of(connect, migrated, case.acme.tenant_id)
        access = await case.opened(list_version=FIRST_LIST)
        for what in LATER_LOOKS:
            refused = await case.ada.get(f"{case.path}/{access}/{what}")
            assert (refused.status_code, refused.json()["code"]) == (409, "support_view_not_covered")
        assert await _reads(case, access) == []
        assert (await case.tenant("GET")).json()["items"][0]["reads"] == 0

        # And when the console's code forgets it, the database still shows nothing.
        for view in SINCE:
            monkeypatch.setitem(SINCE, view, FIRST_LIST)
        for what in LATER_LOOKS:
            refused = await case.ada.get(f"{case.path}/{access}/{what}")
            assert (refused.status_code, refused.json()["code"]) == (409, "support_access_wrong_state")

    with_case(migrated, connect, tenants, scenario)


def test_only_a_tenant_admin_approves(migrated: str, connect: Connect, tenants: list[TenantContext]) -> None:
    async def scenario(case: Case) -> None:
        access = await case.asked()
        others = ("planning-admin", "demand-planner", "supply-planner", "contributor", "approver", "viewer")
        for verb in ("approve", "decline", "end"):
            assert (await case.tenant("POST", f"/{access}:{verb}", *others)).status_code == 403
        assert (await case.tenant("GET", "", *others)).status_code == 403
        globex = await new_tenant(tenants, "globex")
        elsewhere = await case.tenant("POST", f"/{access}:approve", context=globex)
        assert (elsewhere.status_code, elsewhere.json()["code"]) == (404, "support_access_not_found")
        assert (await case.tenant("GET", context=globex)).json()["items"] == []
        # The console has no such step either.
        assert (await case.ada.post(f"{case.path}/{access}:approve")).status_code in (404, 405)
        assert (await case.ada.get(f"{case.path}/{access}")).json()["state"] == "waiting"

    with_case(migrated, connect, tenants, scenario)


def test_a_request_is_answered_once(migrated: str, connect: Connect, tenants: list[TenantContext]) -> None:
    async def scenario(case: Case) -> None:
        access = await case.asked()
        both = await asyncio.gather(
            *(case.tenant("POST", f"/{access}:{verb}") for verb in ("approve", "decline", "approve"))
        )
        assert sorted(answer.status_code for answer in both) == [200, 409, 409]
        late = await case.tenant("POST", f"/{access}:approve")
        assert (late.status_code, late.json()["code"]) == (409, "support_access_wrong_state")
        assert len(await case.log(access)) == 2

    with_case(migrated, connect, tenants, scenario)


def test_one_request_at_a_time_for_each_platform_admin(
    migrated: str, connect: Connect, tenants: list[TenantContext]
) -> None:
    async def scenario(case: Case) -> None:
        both = await asyncio.gather(case.ask(), case.ask())
        assert sorted(answer.status_code for answer in both) == [201, 409]
        first = next(answer.json()["id"] for answer in both if answer.status_code == 201)
        assert (await case.ask(who=case.bob)).status_code == 201
        assert (await case.tenant("POST", f"/{first}:approve")).status_code == 200
        assert (await case.ask()).json()["code"] == "support_access_exists"
        assert (await case.ada.post(f"{case.path}/{first}:end")).json()["state"] == "ended"
        assert (await case.ask()).status_code == 201

    with_case(migrated, connect, tenants, scenario)


def test_an_unanswered_request_ends(migrated: str, connect: Connect, tenants: list[TenantContext]) -> None:
    async def scenario(case: Case) -> None:
        access = await case.asked()
        await case.shift(access, hours=71)
        assert (await case.tenant("GET")).json()["items"][0]["state"] == "waiting"
        await case.shift(access, hours=2)
        assert (await case.tenant("GET")).json()["items"][0]["state"] == "unanswered"
        assert (await case.tenant("POST", f"/{access}:approve")).status_code == 409
        assert (await case.ask()).status_code == 201  # another may be asked for before the scheduler came by

    with_case(migrated, connect, tenants, scenario)


def test_an_end_by_the_tenant_refuses_the_next_read(
    migrated: str, connect: Connect, tenants: list[TenantContext]
) -> None:
    async def scenario(case: Case) -> None:
        access = await case.opened()
        assert await case.look(access) == 200
        ended = (await case.tenant("POST", f"/{access}:end")).json()
        assert (ended["state"], ended["ended_by"], ended["reads"]) == ("ended", "tenant", 1)
        assert {await case.look(access, what) for what in LOOKS} == {409}
        seen = (await case.ada.get(f"{case.path}/{access}")).json()
        assert (seen["state"], seen["ended_by"]) == ("ended", "tenant")
        assert "user-ana" not in str(seen)  # the console is not told which user
        assert (await case.tenant("POST", f"/{access}:end")).status_code == 409

    with_case(migrated, connect, tenants, scenario)


def test_the_platform_admin_ends_it(migrated: str, connect: Connect, tenants: list[TenantContext]) -> None:
    async def scenario(case: Case) -> None:
        waiting = await case.asked()
        assert (await case.bob.post(f"{case.path}/{waiting}:end")).status_code == 404  # only who asked
        assert (await case.ada.post(f"{case.path}/{waiting}:end")).json()["state"] == "withdrawn"
        assert (await case.tenant("POST", f"/{waiting}:approve")).status_code == 409
        access = await case.opened()
        assert await case.look(access, who=case.bob) == 404  # nor may a colleague look
        assert (await case.ada.post(f"{case.path}/{access}:end")).json()["ended_by"] == "platform"
        assert await case.look(access) == 409
        assert [event.action for event in await case.log(waiting)][-1] == "support_access.withdrawn"
        [last] = [event for event in await case.log(access) if event.action == "support_access.ended"]
        assert (last.actor_type, last.actor_id, last.details) == (
            audit.ActorType.PLATFORM_ADMIN,
            ADMIN_ID,
            {"by": "platform", "reads": 0},
        )

    with_case(migrated, connect, tenants, scenario)


def test_a_read_after_the_time_is_refused_without_the_scheduler(
    migrated: str, connect: Connect, tenants: list[TenantContext]
) -> None:
    async def scenario(case: Case) -> None:
        access = await case.opened(hours=4)
        await case.shift(access, hours=3, minutes=58)
        assert await case.look(access) == 200
        await case.shift(access, minutes=3)
        assert await case.look(access) == 409
        [listed] = (await case.tenant("GET")).json()["items"]
        assert (listed["state"], listed["ended_by"], listed["ended_at"]) == ("ended", "time", listed["ends_at"])

    with_case(migrated, connect, tenants, scenario)


def test_an_end_by_time_is_recorded_once(migrated: str, connect: Connect, tenants: list[TenantContext]) -> None:
    async def scenario(case: Case) -> None:
        access = await case.opened(hours=1)
        assert await case.look(access) == 200
        await case.tick()  # nothing is due yet
        assert [event.action for event in await case.log(access)][-1] == "support_access.read"
        await case.shift(access, hours=1, minutes=1)
        admin = await connect(ADMIN, migrated)
        try:
            due = "UPDATE core.due_work SET due_at = due_at - interval '61 minutes' WHERE kind = 'support-access'"
            assert await admin.execute(due) == "UPDATE 1"
            async with work_as(API) as work:  # two schedulers, and a start that is repeated
                for _ in range(2):
                    assert await tenancy.lapse_support_access(work, case.acme, access) is None
            await case.tick()
            assert await admin.fetchval("SELECT count(*) FROM core.due_work WHERE kind = 'support-access'") == 0
        finally:
            await admin.close()
        ends = [event for event in await case.log(access) if event.action == "support_access.ended"]
        assert [(each.actor_type, each.details) for each in ends] == [
            (audit.ActorType.SYSTEM, {"by": "time", "reads": 1})
        ]
        [listed] = (await case.tenant("GET")).json()["items"]
        assert (listed["ended_by"], listed["ended_at"]) == ("time", listed["ends_at"])

    with_case(migrated, connect, tenants, scenario)


def test_every_step_is_in_the_tenants_log(migrated: str, connect: Connect, tenants: list[TenantContext]) -> None:
    async def scenario(case: Case) -> None:
        access = await case.opened(hours=3)
        await case.look(access)
        await case.tenant("POST", f"/{access}:end")
        user, team = audit.ActorType.USER, audit.ActorType.PLATFORM_ADMIN
        assert [(each.actor_type, each.actor_id, each.action, each.details) for each in await case.log(access)] == [
            (team, ADMIN_ID, "support_access.requested", {"hours": 3}),
            (user, "user-ana", "support_access.approved", {"hours": 3, "list_version": LIST_VERSION}),
            (team, ADMIN_ID, "support_access.read", {"view": "forecast_runs"}),
            (user, "user-ana", "support_access.ended", {"by": "tenant", "reads": 1}),
        ]
        assert REASON not in str(await case.log(access))  # a typed text stays out of the log

    with_case(migrated, connect, tenants, scenario)


def test_a_read_that_cannot_be_recorded_reads_nothing(
    migrated: str, connect: Connect, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(case: Case) -> None:
        await rows_of(connect, migrated, case.acme.tenant_id)
        access = await case.opened()
        admin = await connect(ADMIN, migrated)
        try:
            await admin.execute("REVOKE INSERT ON audit.events FROM console_rt")
            assert {await case.look(access, what) for what in LOOKS} == {500}
            [listed] = (await case.tenant("GET")).json()["items"]
            assert listed["reads"] == 0  # the count went back with the record
            await admin.execute("GRANT INSERT ON audit.events TO console_rt")
        finally:
            await admin.close()
        assert await case.look(access) == 200

        # And when the code forgets the record, the database shows nothing.
        async def forgets(*_: object, **__: object) -> UUID:
            return uuid4()

        monkeypatch.setattr(support_reads.tenancy, "record_support_read", forgets)
        for what in LOOKS:
            refused = await case.ada.get(f"{case.path}/{access}/{what}")
            assert (refused.status_code, refused.json()["code"]) == (409, "support_access_wrong_state")

    with_case(migrated, connect, tenants, scenario)


def test_a_look_is_read_only_and_short(migrated: str, connect: Connect, tenants: list[TenantContext]) -> None:
    async def scenario(case: Case) -> None:
        access = UUID(await case.opened())
        async with work_as(CONSOLE) as work:
            reader = support_reads.Reader(work, case.acme, access, audit.Actor.platform_admin(ADMIN_ID))
            async with reader.reading(support_reads.View.FORECAST_RUNS) as connection:
                limits = "SELECT current_setting('transaction_read_only'), current_setting('statement_timeout')"
                assert tuple((await connection.execute(text(limits))).one()) == ("on", "5s")

    with_case(migrated, connect, tenants, scenario)


def test_an_end_between_the_record_and_the_read_is_said(
    migrated: str, connect: Connect, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(case: Case) -> None:
        access = await case.opened()
        real = support_reads.tenancy.record_support_read

        async def then_the_tenant_ends_it(*args: Any, **others: Any) -> UUID:
            event = await real(*args, **others)
            assert (await case.tenant("POST", f"/{access}:end")).status_code == 200
            return event

        monkeypatch.setattr(support_reads.tenancy, "record_support_read", then_the_tenant_ends_it)
        refused = await case.ada.get(f"{case.path}/{access}/data-loads")
        assert (refused.status_code, refused.json()["code"]) == (409, "support_access_wrong_state")

    with_case(migrated, connect, tenants, scenario)


def test_reads_are_counted_and_bounded(migrated: str, connect: Connect, tenants: list[TenantContext]) -> None:
    async def scenario(case: Case) -> None:
        access = await case.opened()
        assert set(await asyncio.gather(*(case.look(access) for _ in range(5)))) == {200}
        assert (await case.tenant("GET")).json()["items"][0]["reads"] == 5
        admin = await connect(ADMIN, migrated)
        try:
            await admin.execute("SET session_replication_role = replica")
            await admin.execute("UPDATE tenancy.support_accesses SET reads = $1", tenancy.MAX_READS - 1)
        finally:
            await admin.close()
        assert await case.look(access) == 200
        refused = await case.ada.get(f"{case.path}/{access}/data-loads")
        assert (refused.status_code, refused.json()["code"]) == (409, "support_reads_used")

    with_case(migrated, connect, tenants, scenario)


def test_a_closed_tenant_ends_it(migrated: str, connect: Connect, tenants: list[TenantContext]) -> None:
    async def scenario(case: Case) -> None:
        await rows_of(connect, migrated, case.acme.tenant_id)
        access = await case.opened()
        assert len((await case.ada.get(f"{case.path}/{access}/forecast-runs")).json()["items"]) == 1
        admin = await connect(ADMIN, migrated)
        try:
            await admin.execute("UPDATE tenancy.tenants SET status = 'closing' WHERE id = $1", case.acme.tenant_id)
        finally:
            await admin.close()
        refused = await case.ada.get(f"{case.path}/{access}/forecast-runs")
        assert (refused.status_code, refused.json()["code"]) == (409, "tenant_not_active")
        [listed] = (await case.ada.get(case.path)).json()["items"]
        assert listed["reads"] == 1  # a refusal is no read
        # Its end by time is written into the log all the same.
        await case.shift(access, hours=2, minutes=1)
        admin = await connect(ADMIN, migrated)
        try:
            await admin.execute(
                "UPDATE core.due_work SET due_at = now() - interval '1 minute' WHERE kind = 'support-access'"
            )
        finally:
            await admin.close()
        await case.tick()
        last = (await case.log(access))[-1]
        assert (last.action, last.details) == ("support_access.ended", {"by": "time", "reads": 1})
        assert (await case.ask()).json()["code"] == "tenant_not_active"
        unknown = await case.ada.get(f"/tenants/{uuid4()}/support-accesses")
        assert unknown.status_code == 404

    with_case(migrated, connect, tenants, scenario)


def test_accesses_are_listed_newest_first_a_page_at_a_time(
    migrated: str, connect: Connect, tenants: list[TenantContext]
) -> None:
    async def scenario(case: Case) -> None:
        made = []
        for _ in range(3):
            made.append(await case.asked())
            await case.ada.post(f"{case.path}/{made[-1]}:end")
        for get in (lambda query: case.ada.get(f"{case.path}{query}"), lambda query: case.tenant("GET", query)):
            first = (await get("?limit=2")).json()
            rest = (await get(f"?limit=2&cursor={first['next_cursor']}")).json()
            assert [each["id"] for each in (*first["items"], *rest["items"])] == made[::-1]
            assert rest["next_cursor"] is None

    with_case(migrated, connect, tenants, scenario)


# ---- who is told ------------------------------------------------------------------------------------------ #


def test_every_tenant_admin_is_told_of_a_request_and_of_an_approval(
    migrated: str, connect: Connect, tenants: list[TenantContext]
) -> None:
    async def deliver(w: World) -> None:
        async with work_as(WORKER) as work:
            async with work.transaction(w.acme) as connection:
                query = "SELECT event_id FROM core.outbox WHERE dispatched_at IS NULL AND topic LIKE 'tenancy.support%'"
                waiting = [row.event_id for row in await connection.execute(text(query))]
            for event_id in waiting:
                assert await deliver_event(work, w.acme, event_id, notifications.consumers(work))

    async def scenario(w: World) -> None:
        await member(w, w.acme, "ana", "tenant-admin")
        await member(w, w.acme, "bia", "tenant-admin", "viewer")
        await member(w, w.acme, "caio", "planning-admin")
        await member(w, w.acme, "davi", "tenant-admin", state="disabled")
        await member(w, w.globex, "gil", "tenant-admin")
        for kind in ("run_completed", "sso_ending"):  # whoever wants no notice at all gets these two
            await w.change(
                "INSERT INTO notifications.preferences (tenant_id, user_id, kind, in_app, mail) "
                "VALUES (:tenant, 'bia', :kind, false, false)",
                tenant=w.acme.tenant_id,
                kind=kind,
            )
        ada = audit.Actor.platform_admin("ada")
        async with work_as(CONSOLE) as work:
            access = await tenancy.ask_for_support_access(work, w.acme, reason=REASON, hours=1, actor=ada)
        await deliver(w)
        asked = ("support_requested", "support", "/admin/support-access")
        for user, seen in {"ana": [asked], "bia": [asked], "caio": [], "davi": []}.items():
            assert await told(w, w.acme, user) == seen
        assert await told(w, w.globex, "gil") == []

        await answer(w.api, w.acme, access.id, approve=True, actor=audit.Actor.user("ana"))
        await deliver(w)
        opened = ("support_opened", "support", "/admin/support-access")
        assert await told(w, w.acme, "bia") == [opened, asked]

        assert [each.value for each in await w.send()] == ["sent"] * 4
        assert {each.to for each in w.mailer.sent} == {"ana@example.test", "bia@example.test"}
        for mail in w.mailer.sent:
            assert "/admin/support-access" in mail.body
            assert REASON not in mail.body and "ada" not in mail.body.split()

    in_world(tenants, scenario)


def test_a_notice_of_support_access_cannot_be_switched_off(
    migrated: str, connect: Connect, tenants: list[TenantContext]
) -> None:
    async def scenario(case: Case) -> None:
        me = signed_in(case.acme, "user-ana", "Ana", "tenant-admin")
        path = "/v1/me/notification-preferences"
        kinds = {each["kind"] for each in (await case.api.get(path, headers=me)).json()["preferences"]}
        assert not {kind for kind in kinds if kind.startswith("support")}
        for kind in ("support_requested", "support_opened"):
            body = {"preferences": [{"kind": kind, "in_app": False, "mail": False}]}
            assert (await case.api.put(path, json=body, headers=me)).status_code == 422

    with_case(migrated, connect, tenants, scenario)


def test_the_migration_goes_back_and_forth(migrated: str) -> None:
    for back in ("5f1c8e3a9d27", "3f7a9c1e5d24", "5b8d1f6a3c97"):  # without the later list, and without support access
        command.downgrade(alembic_config(), back)
        command.upgrade(alembic_config(), "head")
