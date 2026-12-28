"""The routes of a tenant's sign-in through its own provider (issue #37), on a migrated throwaway database: the real
API, and the identity worker's code as `identity_rt` with the identity provider in memory. The real Keycloak is in
test_keycloak_sso.py.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import asyncpg
import httpx
import pytest
from local_database import Connect
from members_support import InMemoryDirectory
from test_ingestion import new_tenant, runtime
from test_me import signed_in
from test_user_locale import with_api

from horizon.core.db_roles import ADMIN, API, IDENTITY
from horizon.core.settings import load_settings
from horizon.core.temporal import tenant_keys
from horizon.core.tenancy import TenantContext
from horizon.modules.audit.api import Actor
from horizon.modules.tenancy import api as tenancy
from horizon.modules.tenancy.application.sso_changes import SsoWorker
from horizon.modules.tenancy.application.sso_outsiders import settle_domains
from horizon.modules.tenancy.domain.errors import RolesFromProvider
from horizon.modules.tenancy.http import sso as routes

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

SYSTEM = Actor.system("t-synthetic:sso-change:1")
SECRET = "synthetic-client-secret"  # noqa: S105
ENTRA = {
    "provider": "entra",
    "directory_id": "00000000-0000-4000-8000-000000000001",
    "client_id": "app",
    "client_secret": SECRET,
    "client_secret_ends_on": "2027-01-05",
}


@dataclass
class Tenant:
    http: httpx.AsyncClient
    context: TenantContext
    directory: InMemoryDirectory
    published: set[str] = field(default_factory=set)  # TXT records

    def me(self, *roles: str) -> dict[str, str]:
        return signed_in(self.context, "user-ana", "Ana", *(roles or ("tenant-admin",)))

    async def ask(self, method: str, path: str, body: object = None, **headers: str) -> httpx.Response:
        return await self.http.request(method, f"/v1/sso{path}", json=body, headers=self.me() | headers)

    async def read(self) -> dict[str, Any]:
        found: dict[str, Any] = (await self.ask("GET", "")).json()
        return found

    async def put(self, provider: dict[str, Any], *, enabled: bool = True, groups: object = ()) -> httpx.Response:
        body = {"provider": provider, "enabled": enabled, "groups": groups}
        etag = (await self.ask("GET", "")).headers["etag"]
        return await self.ask("PUT", "/connection", body, **{"If-Match": etag})

    async def work(self) -> None:
        """What the workflow does."""
        keys = tenant_keys(load_settings())
        assert keys is not None

        async def look_up(name: str) -> frozenset[str]:
            return frozenset(self.published) if name.startswith("_horizon-verification.") else frozenset()

        async with runtime(IDENTITY) as (work, _):
            await SsoWorker(work, self.directory, look_up, keys).apply(self.context, actor=SYSTEM)

    async def prove(self, name: str) -> dict[str, Any]:
        added = await self.ask("POST", "/domains", {"name": name})
        assert added.status_code == 201, added.text
        domain = added.json()
        self.published.add(domain["record_value"])
        assert (await self.ask("POST", f"/domains/{domain['id']}:verify")).json()["state"] == "checking"
        await self.work()
        return next(each for each in (await self.read())["domains"] if each["id"] == domain["id"])


def with_tenants(
    monkeypatch: pytest.MonkeyPatch,
    tenants: list[TenantContext],
    scenario: Callable[[Tenant, Tenant], Awaitable[None]],
) -> None:
    async def not_started(*_: object) -> None:
        """The tests do the workflow's work."""

    monkeypatch.setattr(routes, "start_sso_change", not_started)

    async def run(http: httpx.AsyncClient) -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        directory = InMemoryDirectory(acme.tenant_id, globex.tenant_id)
        for each in (acme, globex):
            directory.user(f"admin@{each.tenant_id}.test", each.tenant_id, roles={"tenant-admin"})
        await scenario(Tenant(http, acme, directory), Tenant(http, globex, directory))

    with_api(run)


def test_a_connection_is_asked_for_made_and_read_back(
    migrated: str, connect: Connect, monkeypatch: pytest.MonkeyPatch, tenants: list[TenantContext]
) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        empty = await acme.read()
        assert (empty["domains"], empty["connection"]) == ([], None)
        assert empty["sign_in_path"].startswith("/sso/acme")
        assert empty["redirect_uri"].endswith(f"/broker/{empty['sign_in_path'].removeprefix('/sso/')}/endpoint")

        proven = await acme.prove("Acme.com")
        assert (proven["name"], proven["state"], proven["error_code"]) == ("acme.com", "proven", None)
        asked = await acme.put(ENTRA, groups=[{"group": "g1", "role": "viewer"}])
        assert asked.status_code == 202, asked.text
        assert (await acme.read())["connection"]["status"] == "running"

        database = await connect(ADMIN, migrated)
        sealed = await database.fetchval("SELECT secret FROM tenancy.sso_connections")
        assert sealed and SECRET.encode() not in sealed
        due = "SELECT due_at <= now() FROM core.due_work WHERE kind = $1 AND tenant_id = $2"
        assert await database.fetchval(due, tenancy.REMINDER_KIND, acme.context.tenant_id)  # its end is looked at
        await acme.work()

        answer = await acme.ask("GET", "")
        made = answer.json()["connection"]
        assert (made["status"], made["enabled"], made["client_secret_ends_on"]) == ("done", True, "2027-01-05")
        assert SECRET not in answer.text
        [federation] = acme.directory.federations.values()
        assert federation.config["clientSecret"] == SECRET and federation.enabled
        assert await database.fetchval("SELECT secret IS NULL AND secret_key IS NULL FROM tenancy.sso_connections")
        assert SECRET not in str(await database.fetch("SELECT * FROM audit.events"))
        actions = await database.fetch("SELECT action FROM audit.events WHERE action LIKE 'sso.%' ORDER BY occurred_at")
        assert [each["action"] for each in actions] == [
            "sso.domain_added",
            "sso.domain_verified",
            "sso.connection_requested",
            "sso.connection_changed",
        ]
        await database.close()

    with_tenants(monkeypatch, tenants, scenario)


def test_the_api_cannot_read_a_client_secret(migrated: str, connect: Connect) -> None:
    async def read() -> None:
        database = await connect(API, migrated)
        try:
            for column in ("secret", "secret_key", "*"):
                with pytest.raises(asyncpg.InsufficientPrivilegeError):
                    await database.fetch(f"SELECT {column} FROM tenancy.sso_connections")  # noqa: S608
        finally:
            await database.close()

    asyncio.run(read())


def test_only_who_manages_sso_reaches_it(
    migrated: str, monkeypatch: pytest.MonkeyPatch, tenants: list[TenantContext]
) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        for role in ("planning-admin", "viewer"):
            assert (await acme.http.get("/v1/sso", headers=acme.me(role))).status_code == 403

    with_tenants(monkeypatch, tenants, scenario)


def test_a_domain_is_proven_only_by_its_own_record_and_belongs_to_one_tenant(
    migrated: str, monkeypatch: pytest.MonkeyPatch, tenants: list[TenantContext]
) -> None:
    async def scenario(acme: Tenant, globex: Tenant) -> None:
        domain = (await acme.ask("POST", "/domains", {"name": "acme.com"})).json()
        acme.published = {f"{domain['record_value']}0", "v=spf1 -all"}
        await acme.ask("POST", f"/domains/{domain['id']}:verify")
        await acme.work()
        [checked] = (await acme.read())["domains"]
        assert (checked["state"], checked["error_code"]) == ("pending", "sso_domain_not_proven")

        assert (await acme.ask("POST", "/domains", {"name": "acme.com"})).json()["code"] == "sso_domain_limit"
        taken = await globex.prove("acme.com")  # whoever publishes the record first has it
        assert taken["state"] == "proven"
        acme.published = {domain["record_value"]}
        await acme.ask("POST", f"/domains/{domain['id']}:verify")
        await acme.work()
        [refused] = (await acme.read())["domains"]
        assert (refused["state"], refused["error_code"]) == ("pending", "sso_domain_taken")

        for method, path in (("POST", f"/domains/{domain['id']}:verify"), ("DELETE", f"/domains/{domain['id']}")):
            assert (await globex.ask(method, path)).status_code == 404

    with_tenants(monkeypatch, tenants, scenario)


def test_what_a_connection_needs(migrated: str, monkeypatch: pytest.MonkeyPatch, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        assert (await acme.put(ENTRA)).json()["code"] == "sso_domain_required"
        without = {name: value for name, value in ENTRA.items() if name != "client_secret"}
        assert (await acme.put(without, enabled=False)).json()["code"] == "sso_secret_required"
        assert (await acme.put({**ENTRA, "provider": "oidc"})).status_code == 422
        for secret in ("**********", "${vault.other}"):  # what Keycloak reads as something else
            assert (await acme.put({**ENTRA, "client_secret": secret}, enabled=False)).status_code == 422
        nul = [{"group": "g\u0000", "role": "viewer"}]
        assert (await acme.put(ENTRA, enabled=False, groups=nul)).status_code == 422
        google = {"provider": "google", "client_id": "app", "client_secret": SECRET}
        pair = [{"group": "g", "role": "viewer"}]
        assert (await acme.put(google, enabled=False, groups=pair)).json()["code"] == "invalid_sso_settings"

        domain = await acme.prove("acme.com")
        body = {"provider": ENTRA, "enabled": True, "groups": []}
        assert (await acme.ask("PUT", "/connection", body)).status_code == 428
        assert (await acme.put(ENTRA)).status_code == 202
        stale = await acme.ask("PUT", "/connection", body, **{"If-Match": '"0"'})
        assert stale.status_code == 412  # one change at a time: the version read is no longer the last
        await acme.work()

        in_use = await acme.ask("DELETE", f"/domains/{domain['id']}")
        assert in_use.json()["code"] == "sso_domain_in_use"
        assert (await acme.put(without, enabled=False)).status_code == 202  # the secret stays
        await acme.work()
        assert (await acme.ask("DELETE", f"/domains/{domain['id']}")).status_code == 202
        await acme.work()
        assert (await acme.read())["domains"] == []

    with_tenants(monkeypatch, tenants, scenario)


def test_a_change_that_failed_in_between_is_completed_and_signs_people_out(
    migrated: str, monkeypatch: pytest.MonkeyPatch, tenants: list[TenantContext]
) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        await acme.prove("acme.com")
        await acme.put(ENTRA)
        await acme.work()
        alias = acme.directory.organizations[acme.context.tenant_id].alias
        person = acme.directory.user("p@acme.com", acme.context.tenant_id, federated=True, providers={alias})

        await acme.put(ENTRA, groups=[{"group": "g1", "role": "viewer"}])
        for step in ("put_federation", "end_sessions"):  # before the change, and after it
            acme.directory.fail = [step]
            with pytest.raises(tenancy.IdentityProviderUnavailable):
                await acme.work()
            assert (await acme.read())["connection"]["status"] == "running" and person.sessions_ended == 0

        await acme.put(ENTRA, groups=[{"group": "g1", "role": "viewer"}])  # asked again, by a workflow of its own
        await acme.work()
        assert (await acme.read())["connection"]["status"] == "done" and person.sessions_ended == 1
        await acme.put(ENTRA, groups=[{"group": "g1", "role": "viewer"}])
        await acme.work()
        assert person.sessions_ended == 1  # nothing changed for them

    with_tenants(monkeypatch, tenants, scenario)


def test_a_removal_asked_for_during_a_check_is_not_lost(
    migrated: str, monkeypatch: pytest.MonkeyPatch, tenants: list[TenantContext]
) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        domain = (await acme.ask("POST", "/domains", {"name": "acme.com"})).json()
        acme.published = {domain["record_value"]}
        await acme.ask("POST", f"/domains/{domain['id']}:verify")
        reached, go_on = acme.directory.pause("limit_to")
        checking = asyncio.create_task(acme.work())
        await asyncio.wait_for(reached.wait(), 30)  # Keycloak has the domain, and the row does not say so yet
        assert (await acme.ask("DELETE", f"/domains/{domain['id']}")).status_code == 202
        go_on.set()
        await checking

        [removing] = (await acme.read())["domains"]
        assert removing["state"] == "removing"
        await acme.work()
        assert (await acme.read())["domains"] == []
        assert acme.directory.domains[f"kc-{acme.context.tenant_id}"] == frozenset()

    with_tenants(monkeypatch, tenants, scenario)


def test_a_connection_can_always_be_switched_off(
    migrated: str, monkeypatch: pytest.MonkeyPatch, tenants: list[TenantContext]
) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        await acme.prove("acme.com")
        await acme.put(ENTRA)
        await acme.work()
        [alias] = acme.directory.federations
        acme.directory.user("p@acme.com", acme.context.tenant_id, federated=True, providers={alias})

        await acme.put({**ENTRA, "client_id": "another"}, enabled=False)  # refused, since people came through
        await acme.work()
        made = (await acme.read())["connection"]
        assert (made["status"], made["error_code"]) == ("failed", "sso_provider_fixed")
        assert acme.directory.federations[alias].enabled is False

    with_tenants(monkeypatch, tenants, scenario)


def test_what_an_unfinished_change_left_in_keycloak_is_settled(
    migrated: str, monkeypatch: pytest.MonkeyPatch, tenants: list[TenantContext]
) -> None:
    async def scenario(acme: Tenant, globex: Tenant) -> None:
        await acme.prove("acme.com")
        ours, theirs = (f"kc-{each.context.tenant_id}" for each in (acme, globex))
        acme.directory.domains |= {ours: frozenset({"acme.com", "left.com"}), theirs: frozenset({"console.com"})}
        async with runtime(IDENTITY) as (work, _):
            for each in (acme, globex):
                await settle_domains(work, each.context, directory=each.directory)
        assert acme.directory.domains[ours] == {"acme.com"}
        assert acme.directory.domains[theirs] == {"console.com"}  # a tenant that named no domain here

    with_tenants(monkeypatch, tenants, scenario)


def test_roles_that_groups_decide_are_not_changed_here(
    migrated: str, monkeypatch: pytest.MonkeyPatch, tenants: list[TenantContext]
) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        person = acme.directory.user("p@acme.com", acme.context.tenant_id, federated=True, roles={"viewer"})

        async def change() -> None:
            async with runtime(IDENTITY) as (work, _):
                await tenancy.set_member_roles(
                    work,
                    acme.context,
                    user_id=person.id,
                    roles=frozenset({"approver"}),
                    actor=SYSTEM,
                    directory=acme.directory,
                )

        await acme.prove("acme.com")
        await acme.put(ENTRA)
        await change()  # no pairs: tenant admins give the roles
        assert person.roles == {"approver"}
        await acme.put(ENTRA, groups=[{"group": "g1", "role": "viewer"}])
        with pytest.raises(RolesFromProvider):
            await change()

    with_tenants(monkeypatch, tenants, scenario)


def test_the_list_says_whose_roles_the_groups_decide(
    migrated: str, monkeypatch: pytest.MonkeyPatch, tenants: list[TenantContext]
) -> None:
    async def scenario(acme: Tenant, globex: Tenant) -> None:
        person = acme.directory.user("p@acme.com", acme.context.tenant_id, federated=True, roles={"viewer"})

        async def said() -> dict[str, tuple[bool, bool]]:
            async with runtime(IDENTITY) as (work, _):
                await tenancy.sync_members(work, acme.context, actor=SYSTEM, directory=acme.directory)
            answer = (await acme.http.get("/v1/members", headers=acme.me())).json()
            for each in answer["items"]:
                assert (await acme.http.get(f"/v1/members/{each['id']}", headers=acme.me())).json() == each
            return {
                each["user_id"]: (each["through_provider"], each["roles_from_provider"]) for each in answer["items"]
            }

        await acme.prove("acme.com")
        await acme.put(ENTRA)
        found = await said()
        assert found.pop(str(person.id)) == (True, False)  # no pairs: tenant admins give the roles
        assert set(found.values()) == {(False, False)}
        await acme.put(ENTRA, groups=[{"group": "g1", "role": "viewer"}])
        found = await said()
        assert found.pop(str(person.id)) == (True, True)
        assert set(found.values()) == {(False, False)}  # the admin with a Horizon account
        assert (await globex.http.get("/v1/members", headers=globex.me())).json()["items"] == []

    with_tenants(monkeypatch, tenants, scenario)
