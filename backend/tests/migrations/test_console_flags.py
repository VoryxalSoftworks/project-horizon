"""A platform admin sees and decides a tenant's feature flags in the admin console, and the API and the workers follow
(issue #549), on a migrated throwaway database and the local cache."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import uuid4

import asyncpg
import httpx
import pytest
from console_support import ADMIN_ID, console, make_tenant, work_as
from redis.asyncio import Redis
from sqlalchemy import text
from test_feature_flags import DARK, OPT_IN, choose, states, with_app
from test_upload_routes import Api

from horizon.core.cache import JITTER, TenantCache
from horizon.core.db_roles import API, CONSOLE, OWNER, WORKER
from horizon.core.http.pagination import PageParams
from horizon.core.settings import load_settings
from horizon.core.tenancy import TenantContext
from horizon.core.tenant_tables import TENANT_SETTING
from horizon.modules.audit import api as audit
from horizon.modules.tenancy import api as tenancy
from horizon.modules.tenancy.application.flags import SAID
from horizon.modules.tenancy.domain import flags
from horizon.modules.tenancy.infrastructure.flags_table import READ_LIMIT, read_said

pytestmark = pytest.mark.integration

Connect = Callable[[str, str], Awaitable[asyncpg.Connection]]  # the `connect` fixture
TENANT_ADMIN = audit.Actor.operator("test")
SCENARIOS, REVIEW = OPT_IN.key, DARK.key  # off here and the tenant's to choose; on here and set per environment


@pytest.fixture(autouse=True)
def registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(flags, "REGISTRY", (OPT_IN, DARK))


async def shown(http: httpx.AsyncClient, tenant: TenantContext) -> dict[str, dict[str, Any]]:
    answer = await http.get(f"/tenants/{tenant.tenant_id}/feature-flags")
    assert answer.status_code == 200
    return {flag["key"]: flag for flag in answer.json()["flags"]}


async def decide(
    http: httpx.AsyncClient,
    tenant: TenantContext,
    key: str,
    enabled: bool | None,  # noqa: FBT001
    version: str = "none",
) -> httpx.Response:
    path = f"/tenants/{tenant.tenant_id}/feature-flags/{key}"
    return await http.put(path, json={"enabled": enabled}, headers={"If-Match": f'"{version}"'})


async def tenant_chooses(tenant: TenantContext, enabled: bool) -> None:  # noqa: FBT001
    async with work_as(API) as work:
        await tenancy.set_flag(work, tenant, SCENARIOS, enabled, actor=TENANT_ADMIN)


async def decisions_of(tenant: TenantContext) -> list[audit.Event]:
    """The platform's decisions in the tenant's log, newest first, as its own admins read them."""
    async with work_as(API) as work:
        events, _ = await audit.list_events(
            work, tenant, audit.EventFilter(action="platform_flag.changed"), PageParams(limit=100, cursor=None)
        )
    return events


def test_every_flag_is_shown_with_what_decided_it(migrated: str) -> None:
    async def scenario() -> list[dict[str, dict[str, Any]]]:
        acme = await make_tenant("acme")
        async with console() as http:
            seen = [await shown(http, acme)]
            await tenant_chooses(acme, True)
            seen.append(await shown(http, acme))
            assert (await decide(http, acme, SCENARIOS, False)).status_code == 200
            seen.append(await shown(http, acme))
        return seen

    default, chosen, decided = asyncio.run(scenario())

    assert list(default) == [REVIEW, SCENARIOS]
    assert default[REVIEW] == {
        "key": REVIEW,
        "description": "the review screen",
        "expires": "2099-01-01",
        "enabled": True,
        "decided_by": "environment",
        "environment": True,
        "tenant_choice": False,
        "tenant": None,
        "platform": None,
        "version": "none",
    }
    said = [(one[SCENARIOS]["enabled"], one[SCENARIOS]["decided_by"]) for one in (default, chosen, decided)]
    assert said == [(False, "environment"), (True, "tenant"), (False, "platform")]
    assert decided[SCENARIOS]["tenant"] is True  # its own choice is kept, and shown


def test_a_flag_that_the_tenant_may_not_choose_is_turned_off_and_on(migrated: str) -> None:
    async def scenario() -> tuple[httpx.Response, httpx.Response, bool]:
        acme = await make_tenant("acme")
        async with console() as http:
            off = await decide(http, acme, REVIEW, False)
            on = await decide(http, acme, REVIEW, True, off.json()["version"])
        async with work_as(API) as work:
            return off, on, await tenancy.flag_enabled(work, acme, REVIEW, "production")  # off there by default

    off, on, followed = asyncio.run(scenario())

    assert (off.status_code, off.json()["enabled"], off.headers["etag"]) == (200, False, '"1"')
    assert (on.status_code, on.json()["enabled"], on.json()["decided_by"]) == (200, True, "platform")
    assert followed is True


def test_the_platform_wins_and_giving_back_restores_the_tenants_choice(migrated: str) -> None:
    async def scenario() -> tuple[bool, dict[str, Any], bool]:
        acme = await make_tenant("acme")
        await tenant_chooses(acme, True)
        async with console() as http, work_as(API) as work:
            first = await decide(http, acme, SCENARIOS, False)
            during = await tenancy.flag_enabled(work, acme, SCENARIOS, "local")
            back = await decide(http, acme, SCENARIOS, None, first.json()["version"])
            return during, back.json(), await tenancy.flag_enabled(work, acme, SCENARIOS, "local")

    during, back, after = asyncio.run(scenario())

    assert (during, after) == (False, True)
    assert (back["enabled"], back["decided_by"], back["platform"], back["version"]) == (True, "tenant", None, "2")


def test_a_stale_version_is_refused(migrated: str) -> None:
    async def scenario() -> tuple[list[tuple[int, str | None]], dict[str, Any], int]:
        acme = await make_tenant("acme")
        async with console() as http:
            await decide(http, acme, SCENARIOS, True)
            await decide(http, acme, SCENARIOS, None, "1")
            path = f"/tenants/{acme.tenant_id}/feature-flags/{SCENARIOS}"
            answers = [
                await decide(http, acme, SCENARIOS, False, "1"),
                await decide(http, acme, SCENARIOS, False),  # given back is not the same as never decided
                await http.put(path, json={"enabled": False}),
            ]
            now = (await shown(http, acme))[SCENARIOS]
        return [(one.status_code, one.json().get("code")) for one in answers], now, len(await decisions_of(acme))

    answers, now, recorded = asyncio.run(scenario())

    assert answers == [(412, "precondition_failed"), (412, "precondition_failed"), (428, "precondition_required")]
    assert (now["platform"], now["version"], recorded) == (None, "2", 2)


def test_two_first_decisions_at_once(migrated: str) -> None:
    """Before the first decision there is no row to lock."""

    async def scenario() -> tuple[list[int], int]:
        acme = await make_tenant("acme")
        async with console() as http:
            both = await asyncio.gather(decide(http, acme, SCENARIOS, True), decide(http, acme, SCENARIOS, False))
        return sorted(one.status_code for one in both), len(await decisions_of(acme))

    assert asyncio.run(scenario()) == ([200, 412], 1)


def test_a_change_waits_for_the_one_before_it_and_then_finds_another_version(migrated: str, connect: Connect) -> None:
    """Two people change the same decision, and the second one's request arrives while the first one's holds the row.
    The insert before the lock does not wait for a row that is only held, so only the lock makes the second wait."""
    waiting = "SELECT count(*) FROM pg_locks WHERE NOT granted AND pg_backend_pid() = ANY (pg_blocking_pids(pid))"

    async def scenario() -> tuple[int, dict[str, Any]]:
        acme = await make_tenant("acme")
        first = await connect(CONSOLE, migrated)
        try:
            async with console() as http:
                await decide(http, acme, SCENARIOS, True)
                async with first.transaction():
                    await first.execute(f"SET LOCAL {TENANT_SETTING} = '{acme.tenant_id}'")
                    await first.execute("SELECT version FROM tenancy.platform_flags FOR UPDATE")
                    second = asyncio.create_task(decide(http, acme, SCENARIOS, False, "1"))
                    async with asyncio.timeout(20):
                        while not await first.fetchval(waiting):
                            await asyncio.sleep(0.02)
                    await first.execute("UPDATE tenancy.platform_flags SET enabled = NULL, version = 2")
                return (await second).status_code, (await shown(http, acme))[SCENARIOS]
        finally:
            await first.close()

    status, now = asyncio.run(scenario())

    assert (status, now["platform"], now["version"]) == (412, None, "2")


def test_the_read_has_its_own_time_limit(migrated: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The 60 seconds count on it, so a process that lets its statements run longer does not stretch them."""
    monkeypatch.setenv("HORIZON_PG_STATEMENT_TIMEOUT_MS", "120000")

    async def scenario() -> list[str]:
        acme = await make_tenant("acme")
        seen = []
        async with work_as(API) as work, work.transaction(acme) as connection:
            for read in (False, True):
                if read:
                    await read_said(connection)
                seen.append(str((await connection.exec_driver_sql("SHOW statement_timeout")).scalar_one()))
        return seen

    assert asyncio.run(scenario()) == ["2min", f"{READ_LIMIT}s"]


def test_an_unknown_flag_and_an_erased_tenant_are_refused(migrated: str) -> None:
    async def scenario() -> tuple[list[tuple[int, str]], int]:
        acme, nobody = await make_tenant("acme"), TenantContext(uuid4())
        async with console() as http:
            answers = [
                await decide(http, acme, "planning.scenarois", True),
                await decide(http, nobody, SCENARIOS, True),
                await http.get(f"/tenants/{nobody.tenant_id}/feature-flags"),
                await http.put(
                    f"/tenants/{acme.tenant_id}/feature-flags/{SCENARIOS}", json={}, headers={"If-Match": '"none"'}
                ),
            ]
            async with work_as(OWNER) as work, work.transaction(acme) as connection:
                await connection.execute(text("UPDATE tenancy.tenants SET status = 'erased'"))
            answers.append(await decide(http, acme, SCENARIOS, True))
        return [(one.status_code, one.json()["code"]) for one in answers], len(await decisions_of(acme))

    answers, recorded = asyncio.run(scenario())

    assert answers == [
        (404, "flag_not_found"),
        (404, "tenant_not_found"),
        (404, "tenant_not_found"),
        (422, "validation_failed"),
        (409, "tenant_erased"),
    ]
    assert recorded == 0


def test_a_tenant_cannot_choose_while_the_platform_decides(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api) -> tuple[list[tuple[int, str | None]], dict[str, bool]]:
        acme = await make_tenant("acme")
        async with console() as http:
            first = await decide(http, acme, SCENARIOS, False)
            refused = await choose(api, acme, SCENARIOS, True)
            assert (await shown(http, acme))[SCENARIOS]["tenant"] is None  # nothing was saved
            await decide(http, acme, SCENARIOS, None, first.json()["version"])
        taken = await choose(api, acme, SCENARIOS, True)
        return [(one.status_code, one.json().get("code")) for one in (refused, taken)], await states(api, acme)

    answers, after = with_app(scenario)

    assert answers == [(409, "flag_not_tenant_choice"), (200, None)]
    assert after[SCENARIOS] is True


def test_the_api_follows_once_its_cached_answer_ends(migrated: str, tenants: list[TenantContext]) -> None:
    """The console cannot reach the cache, so the API's answer is as old as the cache keeps it, and no older."""

    async def scenario(api: Api) -> tuple[list[bool], list[int]]:
        acme = await make_tenant("acme")
        url = load_settings().cache_url
        assert url is not None
        async with Redis.from_url(url.get_secret_value()) as valkey, console() as http:
            seen = [(await states(api, acme))[SCENARIOS]]
            assert (await decide(http, acme, SCENARIOS, True)).status_code == 200
            seen.append((await states(api, acme))[SCENARIOS])
            kept = [key async for key in valkey.scan_iter(f"t:{{{acme.tenant_id}}}:c:{SAID.name}:*")]
            values = [key for key in kept if not key.endswith(b":gen")]
            left = [await valkey.pttl(key) for key in values]
            await valkey.delete(*values)  # what the end of its time does
            seen.append((await states(api, acme))[SCENARIOS])
        return seen, left

    seen, left = with_app(scenario)

    assert seen == [False, False, True]
    assert len(left) == 1
    assert 0 < left[0] <= SAID.ttl * (1 + JITTER) * 1000


def test_the_api_follows_at_once_while_the_cache_is_down(migrated: str) -> None:
    async def scenario() -> list[bool]:
        acme = await make_tenant("acme")
        async with Redis.from_url("redis://127.0.0.1:1") as nobody, work_as(API) as work, console() as http:
            cache = TenantCache(nobody)
            seen = [await tenancy.flag_enabled(work, acme, SCENARIOS, "local", cache)]
            await decide(http, acme, SCENARIOS, True)
            seen.append(await tenancy.flag_enabled(work, acme, SCENARIOS, "local", cache))
        return seen

    assert asyncio.run(scenario()) == [False, True]


def test_a_worker_follows_at_its_next_question(migrated: str) -> None:
    async def scenario() -> list[bool]:
        acme = await make_tenant("acme")
        async with work_as(WORKER) as work, console() as http:
            seen = [await tenancy.flag_enabled(work, acme, REVIEW, "local")]
            await decide(http, acme, REVIEW, False)
            seen.append(await tenancy.flag_enabled(work, acme, REVIEW, "local"))
            seen.append((await tenancy.feature_flags(work, acme, "local"))[REVIEW])
        return seen

    assert asyncio.run(scenario()) == [True, False, False]


def test_the_tenant_reads_who_decided_its_flag(migrated: str) -> None:
    async def scenario() -> list[audit.Event]:
        acme = await make_tenant("acme")
        async with console() as http:
            await decide(http, acme, SCENARIOS, True)
            await decide(http, acme, SCENARIOS, False, "1")
            await decide(http, acme, SCENARIOS, None, "2")
        return await decisions_of(acme)

    events = asyncio.run(scenario())

    assert [event.details for event in reversed(events)] == [
        {"decision": "on", "previous": "none"},
        {"decision": "off", "previous": "on"},
        {"decision": "none", "previous": "off"},
    ]
    assert {(event.actor_type, event.actor_id) for event in events} == {(audit.ActorType.PLATFORM_ADMIN, ADMIN_ID)}
    assert {(event.target_type, event.target_id) for event in events} == {("feature_flag", SCENARIOS)}
    assert {(event.ip, event.user_agent) for event in events} == {(None, None)}  # no address of the team's


def test_the_same_decision_records_nothing(migrated: str) -> None:
    async def scenario() -> tuple[list[tuple[int, str]], int]:
        acme = await make_tenant("acme")
        async with console() as http:
            answers = [
                await decide(http, acme, SCENARIOS, None),
                await decide(http, acme, SCENARIOS, True),
                await decide(http, acme, SCENARIOS, True, "1"),
            ]
        return [(one.status_code, one.json()["version"]) for one in answers], len(await decisions_of(acme))

    assert asyncio.run(scenario()) == ([(200, "none"), (200, "1"), (200, "1")], 1)


def test_a_change_whose_event_cannot_be_written_is_not_made(migrated: str, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fails(*_: object, **__: object) -> None:
        raise RuntimeError("the log took no event")

    async def scenario() -> tuple[int, dict[str, Any]]:
        acme = await make_tenant("acme")
        async with console() as http:
            with monkeypatch.context() as patched:
                patched.setattr(audit, "record", fails)
                answer = await decide(http, acme, SCENARIOS, True)
            return answer.status_code, (await shown(http, acme))[SCENARIOS]

    status, after = asyncio.run(scenario())

    assert (status, after["platform"], after["version"]) == (500, None, "none")


def test_a_decision_reaches_only_the_tenant_named(migrated: str, connect: Connect) -> None:
    insert = "INSERT INTO tenancy.platform_flags (tenant_id, key, enabled, version) VALUES ($1, 'x.y', true, 1)"

    async def scenario() -> tuple[dict[str, Any], int]:
        acme, globex = await make_tenant("acme"), await make_tenant("globex")
        async with console() as http:
            await decide(http, acme, SCENARIOS, True)
            other = (await shown(http, globex))[SCENARIOS]
        connection = await connect(CONSOLE, migrated)
        try:  # and the database refuses it, whatever the code does
            await connection.execute(f"SET {TENANT_SETTING} = '{globex.tenant_id}'")
            visible = int(await connection.fetchval("SELECT count(*) FROM tenancy.platform_flags"))
            with pytest.raises(asyncpg.InsufficientPrivilegeError, match="row-level security"):
                await connection.execute(insert, acme.tenant_id)
        finally:
            await connection.close()
        return other, visible

    other, visible = asyncio.run(scenario())

    assert (other["enabled"], other["decided_by"], visible) == (False, "environment", 0)


def test_only_the_consoles_role_writes_a_decision(migrated: str, connect: Connect) -> None:
    async def scenario() -> None:
        acme = await make_tenant("acme")
        refused = {
            API: ["INSERT INTO tenancy.platform_flags (tenant_id, key, version) VALUES ($1, 'x.y', 1)"],
            WORKER: ["INSERT INTO tenancy.platform_flags (tenant_id, key, version) VALUES ($1, 'x.y', 1)"],
            CONSOLE: [  # it neither deletes a decision, moves it, nor writes the tenant's own choice
                "DELETE FROM tenancy.platform_flags WHERE tenant_id = $1",
                "UPDATE tenancy.platform_flags SET key = 'x.z' WHERE tenant_id = $1",
                "INSERT INTO tenancy.feature_flags (tenant_id, key, enabled) VALUES ($1, 'x.y', true)",
            ],
        }
        for role, statements in refused.items():
            connection = await connect(role, migrated)
            try:
                await connection.execute(f"SET {TENANT_SETTING} = '{acme.tenant_id}'")
                for statement in statements:
                    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="permission denied"):
                        await connection.execute(statement, acme.tenant_id)
            finally:
                await connection.close()

    asyncio.run(scenario())
