"""A platform admin reads tenants and changes their plan and limits in the admin console (issue #114, ADR-0031)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import httpx
import pytest
from console_support import ADMIN_ID, console, make_tenant, work_as
from sqlalchemy import text

from horizon.core.db_roles import API, OWNER
from horizon.core.http.pagination import PageParams
from horizon.core.tenancy import TenantContext
from horizon.modules.audit import api as audit
from horizon.modules.billing import api as billing

pytestmark = pytest.mark.integration

ESSENCIAL = {"plan": "essencial", "active_series_limit": None, "planner_seats_limit": None}
OWN_LIMITS = {"plan": "profissional", "active_series_limit": 80_000, "planner_seats_limit": 12}


async def put(http: httpx.AsyncClient, tenant: TenantContext, body: dict[str, Any], version: str) -> httpx.Response:
    return await http.put(f"/tenants/{tenant.tenant_id}/plan", json=body, headers={"If-Match": version})


async def changes_of(tenant: TenantContext) -> list[audit.Event]:
    """The plan changes in the tenant's log, newest first, as its own admins read it."""
    async with work_as(API) as work:
        events, _ = await audit.list_events(
            work, tenant, audit.EventFilter(action="subscription.changed"), PageParams(limit=100, cursor=None)
        )
    return events


def test_a_platform_admin_changes_plan_and_limits(migrated: str) -> None:
    async def scenario() -> tuple[httpx.Response, httpx.Response, httpx.Response, httpx.Response]:
        acme = await make_tenant("acme", "Acme Foods")
        async with console() as http:
            before = await http.get(f"/tenants/{acme.tenant_id}")
            first = await put(http, acme, ESSENCIAL, before.headers["etag"])
            second = await put(http, acme, OWN_LIMITS, first.headers["etag"])
            return before, first, second, await http.get(f"/tenants/{acme.tenant_id}")

    before, first, second, after = asyncio.run(scenario())

    assert (before.status_code, before.json()["plan"], before.headers["etag"]) == (200, None, '"none"')
    assert first.status_code == second.status_code == 200
    seen = after.json()
    assert (seen["slug"], seen["name"], seen["status"]) == ("acme", "Acme Foods", "active")
    assert {key: seen["plan"][key] for key in OWN_LIMITS} == OWN_LIMITS
    assert after.headers["etag"] == second.headers["etag"] != first.headers["etag"]
    limits = {one["meter"]: one["limit"] for one in seen["usage"]}
    assert limits == {"active_series": 80_000, "planner_seats": 12, "storage_bytes": None}


def test_a_stale_version_is_refused(migrated: str) -> None:
    async def scenario() -> tuple[list[tuple[int, str | None]], int]:
        acme = await make_tenant("acme")
        async with console() as http:
            read = (await http.get(f"/tenants/{acme.tenant_id}")).headers["etag"]
            # two admins who read the same version, at once: before the first plan there is no row to lock
            both = await asyncio.gather(put(http, acme, ESSENCIAL, read), put(http, acme, OWN_LIMITS, read))
            without = await http.put(f"/tenants/{acme.tenant_id}/plan", json=ESSENCIAL)
        answers = [(one.status_code, one.json().get("code")) for one in (*both, without)]
        return answers, len(await changes_of(acme))

    answers, recorded = asyncio.run(scenario())

    assert sorted(answers[:2], key=lambda one: one[0]) == [(200, None), (412, "precondition_failed")]
    assert answers[2] == (428, "precondition_required")
    assert recorded == 1


def test_the_tenant_reads_who_changed_its_plan(migrated: str) -> None:
    async def scenario() -> list[audit.Event]:
        acme = await make_tenant("acme")
        async with console() as http:
            first = await put(http, acme, ESSENCIAL, '"none"')
            second = await put(http, acme, OWN_LIMITS, first.headers["etag"])
            same = await put(http, acme, OWN_LIMITS, second.headers["etag"])
            assert same.headers["etag"] == second.headers["etag"]  # nothing changed, so nothing is recorded
        return await changes_of(acme)

    newest, oldest = asyncio.run(scenario())

    assert (newest.actor_type, newest.actor_id) == (audit.ActorType.PLATFORM_ADMIN, ADMIN_ID)
    assert newest.ip is None and newest.user_agent is None  # the tenant reads this: no address of the team's
    assert newest.details == {
        "plan": "profissional",
        "active_series_limit": 80_000,
        "planner_seats_limit": 12,
        "frozen_plan_years": None,
        "previous_plan": "essencial",  # enough to put it back
        "previous_active_series_limit": None,
        "previous_planner_seats_limit": None,
    }
    assert oldest.details["previous_plan"] is None


def test_a_failed_change_leaves_no_event(migrated: str) -> None:
    async def scenario() -> tuple[list[tuple[int, str]], list[audit.Event]]:
        acme = await make_tenant("acme")
        async with console() as http:
            unknown = await put(http, acme, {**ESSENCIAL, "plan": "gold"}, '"none"')
            negative = await put(http, acme, {**ESSENCIAL, "planner_seats_limit": 0}, '"none"')
            partial = await put(http, acme, {"plan": "essencial"}, '"none"')  # a limit left out is not "the plan's"
        answers = [(one.status_code, one.json()["code"]) for one in (unknown, negative, partial)]
        return answers, await changes_of(acme)

    answers, events = asyncio.run(scenario())

    assert answers == [(422, "invalid_plan"), (422, "validation_failed"), (422, "validation_failed")]
    assert events == []


def test_a_change_whose_event_cannot_be_written_is_not_made(migrated: str, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fails(*_: object, **__: object) -> None:
        raise RuntimeError("the log took no event")

    async def scenario() -> tuple[int, object, int]:
        acme = await make_tenant("acme")
        async with console() as http:
            with monkeypatch.context() as patched:
                patched.setattr(audit, "record", fails)
                answer = await put(http, acme, ESSENCIAL, '"none"')
            plan = (await http.get(f"/tenants/{acme.tenant_id}")).json()["plan"]
        return answer.status_code, plan, len(await changes_of(acme))

    assert asyncio.run(scenario()) == (500, None, 0)


def test_the_contracts_years_of_frozen_plans_are_kept(migrated: str) -> None:
    """They decide what retention deletes, so only the operator's command changes them."""

    async def scenario() -> tuple[int, httpx.Response]:
        acme = await make_tenant("acme")
        async with work_as(API) as work:
            await billing.set_plan(
                work,
                acme,
                "enterprise",
                active_series_limit=None,
                frozen_plan_years=7,
                actor=audit.Actor.operator("set-plan"),
                now=datetime.now(UTC),
            )
        async with console() as http:
            read = await http.get(f"/tenants/{acme.tenant_id}")
            refused = await put(http, acme, {**ESSENCIAL, "frozen_plan_years": 2}, read.headers["etag"])
            return refused.status_code, await put(http, acme, ESSENCIAL, read.headers["etag"])

    refused, changed = asyncio.run(scenario())

    assert refused == 422
    assert (changed.json()["plan"], changed.json()["frozen_plan_years"]) == ("essencial", 7)


def test_an_erased_tenant_is_refused(migrated: str) -> None:
    async def scenario() -> tuple[int, str, int]:
        acme = await make_tenant("acme")
        async with work_as(OWNER) as work, work.transaction(acme) as connection:
            await connection.execute(text("UPDATE tenancy.tenants SET status = 'erased'"))
        async with console() as http:
            answer = await put(http, acme, ESSENCIAL, '"none"')
        return answer.status_code, answer.json()["code"], len(await changes_of(acme))

    assert asyncio.run(scenario()) == (409, "tenant_erased", 0)


def test_a_tenant_that_does_not_exist_is_not_found(migrated: str) -> None:
    nobody = TenantContext(uuid4())

    async def scenario() -> list[tuple[int, str]]:
        async with console() as http:
            answers = [await http.get(f"/tenants/{nobody.tenant_id}"), await put(http, nobody, ESSENCIAL, '"none"')]
        return [(answer.status_code, answer.json()["code"]) for answer in answers]

    assert asyncio.run(scenario()) == [(404, "tenant_not_found")] * 2


def test_the_tenants_are_listed_by_slug_a_page_at_a_time(migrated: str) -> None:
    async def scenario() -> tuple[list[str], list[str], httpx.Response, httpx.Response]:
        for slug in ("globex", "acme-north", "initech", "acme"):
            await make_tenant(slug)
        async with console() as http:
            seen: list[str] = []
            cursor: str | None = ""
            while cursor is not None:
                page = await http.get("/tenants", params={"limit": 3, **({"cursor": cursor} if cursor else {})})
                seen += [one["slug"] for one in page.json()["items"]]
                cursor = page.json()["next_cursor"]
            found = (await http.get("/tenants", params={"slug": "acme"})).json()["items"]
            first = (await http.get("/tenants", params={"limit": 1})).json()["next_cursor"]
            other = await http.get("/tenants", params={"slug": "acme", "cursor": first})
            wildcard = await http.get("/tenants", params={"slug": "a%"})
        return seen, [one["slug"] for one in found], other, wildcard

    seen, found, other, wildcard = asyncio.run(scenario())

    assert seen == ["acme", "acme-north", "globex", "initech"]
    assert found == ["acme", "acme-north"]
    assert (other.status_code, other.json()["code"]) == (400, "invalid_cursor")
    assert wildcard.status_code == 422
