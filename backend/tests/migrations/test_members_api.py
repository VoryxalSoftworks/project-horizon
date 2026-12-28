"""User invitations and tenant membership over HTTP (issue #77, ADR-0023), on a migrated throwaway database and the
local stack: the real API with Keycloak's own access tokens, an in-process identity worker as `identity_rt` with the
realm's members client, and the mail read from Mailpit.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import httpx
import jwt
import pytest
from sqlalchemy import text
from temporalio.worker import Worker
from test_access_revocation import admin, events, new_tenant, operator, refresh, support
from test_ingestion import grants

from horizon.core.database import create_database_engine
from horizon.core.db_roles import IDENTITY
from horizon.core.operator import operator_context
from horizon.core.settings import load_settings
from horizon.core.temporal import connect
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.runs import GrantRuns
from horizon.entrypoints.api import create_app
from horizon.modules.audit import api as audit
from horizon.modules.tenancy import api as tenancy

__all__ = ["admin"]  # the fixture
pytestmark = pytest.mark.integration

SYNC = audit.Actor.operator("members-sync")
PASSWORD = "Synthetic-" + secrets.token_urlsafe(12)


@pytest.fixture(scope="module")
def mailbox() -> Iterator[Any]:
    box = support.Mailbox()
    yield box
    box.close()


@dataclass
class Stack:
    """The API, its worker, and a tenant with an admin signed in."""

    http: httpx.AsyncClient
    keycloak: Any  # keycloak_support.Admin
    mailbox: Any
    tenant: tenancy.Tenant
    organization_id: str
    admin_user: Any  # keycloak_support.User
    token: str

    @property
    def me(self) -> dict[str, str]:
        return bearer(self.token)

    async def ended(self, asked: httpx.Response) -> dict[str, Any]:
        """The change that `asked` started, once it is no longer running."""
        assert asked.status_code == 202, asked.text
        async with asyncio.timeout(60):
            while True:
                change = (await self.http.get(asked.headers["location"], headers=self.me)).json()
                if change["status"] != "running":
                    return change  # type: ignore[no-any-return]
                await asyncio.sleep(0.2)

    async def invite(self, email: str, *roles: str, locale: str = "pt-BR") -> dict[str, Any]:
        body = {"email": email, "roles": list(roles or ("viewer",)), "locale": locale}
        change = await self.ended(await self.http.post("/v1/invitations", json=body, headers=self.me))
        account = await asyncio.to_thread(self.keycloak.get, "/users", email=email.lower(), exact="true")
        for each in account:
            self.keycloak.track(f"/users/{each['id']}")
        return change

    async def member(self, email: str) -> dict[str, Any] | None:
        found = (await self.http.get("/v1/members?limit=100", headers=self.me)).json()["items"]
        return next((each for each in found if each["email"] == email), None)

    async def events(self) -> list[audit.Event]:
        return await asyncio.to_thread(events, self.tenant.id)

    async def set_up(self, email: str) -> Any:  # noqa: ANN401 - keycloak_support.User
        """Follow the mailed link, set a password, and sign in with a new second factor. The user and their tokens."""
        link = await asyncio.to_thread(self.mailbox.link_to, email)

        def enrol() -> tuple[Any, dict[str, str]]:
            with support.Browser() as browser:
                browser.follow_access_link(link, new_password=PASSWORD)
            user_id = self.keycloak.get("/users", email=email, exact="true")[0]["id"]
            user = support.User(user_id, email, PASSWORD, self.tenant.id, None, email)
            login = support.browser_login(user, set_up_otp=True)
            assert login.tokens is not None, login.page
            return support.User(user_id, email, PASSWORD, self.tenant.id, login.otp_secret, email), login.tokens

        return await asyncio.to_thread(enrol)

    async def joined(self, email: str, *roles: str) -> tuple[Any, dict[str, str]]:
        """A member who accepted an invitation, and the tokens they hold afterwards."""
        assert (await self.invite(email, *roles))["status"] == "done"
        user, tokens = await self.set_up(email)
        accepted = await self.http.post("/v1/invitations:accept", headers=bearer(tokens["access_token"]))
        assert (await self.ended(accepted))["status"] == "done"
        renewed = await asyncio.to_thread(refresh, tokens)
        assert renewed.status_code == 200, renewed.text  # accepting ends no session
        return user, renewed.json()


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def address() -> str:
    return f"i-{secrets.token_hex(6)}@example.test"


def roles_of(token: str) -> set[str]:
    claims = jwt.decode(token, options={"verify_signature": False})
    return set(claims.get("resource_access", {}).get("horizon-api", {}).get("roles", []))


def with_stack(keycloak: Any, mailbox: Any, scenario: Callable[[Stack], Awaitable[None]]) -> None:  # noqa: ANN401
    tenant, organization_id = new_tenant(keycloak)
    user = keycloak.user(organization_id, roles=("tenant-admin",), tenant_id=tenant.id)
    login = support.browser_login(user)
    assert login.tokens is not None
    token = login.tokens["access_token"]

    async def run() -> None:
        app = create_app(load_settings())
        settings = load_settings(local_database_role=IDENTITY)
        engine = create_database_engine(settings)
        work = UnitOfWork(engine)
        client = await connect(settings)
        try:
            async with httpx.AsyncClient(timeout=10) as provider:
                directory = tenancy.KeycloakOrganizations.for_members(settings, provider)
                async with (
                    app.router.lifespan_context(app),
                    Worker(
                        client,
                        task_queue=tenancy.IDENTITY_TASK_QUEUE,
                        workflows=tenancy.WORKFLOWS,
                        activities=list(tenancy.member_activities(work, directory)),
                        interceptors=[TenantGrantInterceptor(grants(), GrantRuns.in_postgres(work))],
                    ),
                    httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api") as http,
                ):
                    await scenario(Stack(http, keycloak, mailbox, tenant, organization_id, user, token))
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_an_invited_user_accepts_signs_in_and_holds_the_roles(migrated: str, admin: Any, mailbox: Any) -> None:  # noqa: ANN401, F811
    async def scenario(stack: Stack) -> None:
        email = address()
        change = await stack.invite(email.upper(), "demand-planner", "viewer")
        assert (change["kind"], change["status"], change["error_code"]) == ("invite", "done", None)
        invited = await stack.member(email)
        assert invited is not None and invited["id"] == change["member_id"]
        assert (invited["state"], invited["roles"]) == ("invited", ["demand-planner", "viewer"])
        assert invited["expires_at"] is not None

        # Before accepting: a token of the tenant, no role, nothing but /v1/me.
        user, tokens = await stack.set_up(email)
        them = bearer(tokens["access_token"])
        me = (await stack.http.get("/v1/me", headers=them)).json()
        assert (me["tenant"]["id"], me["roles"], me["user_id"]) == (str(stack.tenant.id), [], user.id)
        for path in ("/v1/members", "/v1/items", "/v1/events"):
            assert (await stack.http.get(path, headers=them)).status_code == 403, path

        accepted = await stack.http.post("/v1/invitations:accept", headers=them)
        assert (await stack.ended(accepted))["status"] == "done"
        renewed = await asyncio.to_thread(refresh, tokens)  # no new sign-in
        token = renewed.json()["access_token"]
        assert roles_of(token) == {"demand-planner", "viewer"}
        assert (await stack.http.get("/v1/items", headers=bearer(token))).status_code == 200
        member = await stack.member(email)
        assert member is not None and (member["state"], member["expires_at"]) == ("active", None)

        again = await stack.http.post("/v1/invitations:accept", headers=bearer(token))
        assert (again.status_code, again.json()["code"]) == (404, "invitation_not_found")
        body = {"email": email, "roles": ["approver"]}
        taken = await stack.http.post("/v1/invitations", json=body, headers=stack.me)
        assert (taken.status_code, taken.json()["code"]) == (409, "member_exists")

    with_stack(admin, mailbox, scenario)


@pytest.mark.parametrize(
    ("locale", "subject", "words"),
    [
        ("pt-BR", "Seu convite para o Horizon", ("Olá,", "O link vale por 3 dias")),
        ("en", "Your invitation to Horizon", ("Hello,", "The link is valid for 3 days")),
    ],
)
def test_the_invitation_is_mailed_in_the_language_asked_for(
    migrated: str,
    admin: Any,  # noqa: ANN401, F811
    mailbox: Any,  # noqa: ANN401
    locale: str,
    subject: str,
    words: tuple[str, ...],
) -> None:
    async def scenario(stack: Stack) -> None:
        email = address()
        assert (await stack.invite(email, locale=locale))["status"] == "done"
        link = await asyncio.to_thread(mailbox.link_to, email)
        mail = mailbox.newest(email)
        assert mail["Subject"] == subject
        for part in (mail["Text"], mail["HTML"]):
            assert all(word in part for word in words), part
        assert link in mail["Text"]

    with_stack(admin, mailbox, scenario)


def test_an_address_is_invited_again_in_another_language(migrated: str, admin: Any, mailbox: Any) -> None:  # noqa: ANN401, F811
    async def scenario(stack: Stack) -> None:
        email = address()
        first = await stack.invite(email, "viewer", locale="pt-BR")
        before = stack.keycloak.get("/users", email=email, exact="true")[0]
        second = await stack.invite(email, "approver", locale="en")
        assert (second["status"], second["member_id"]) == ("done", first["member_id"])
        await asyncio.to_thread(mailbox.link_to, email, after=1)
        assert mailbox.newest(email)["Subject"] == "Your invitation to Horizon"
        after = stack.keycloak.get(f"/users/{before['id']}")
        kept = ("enabled", "emailVerified", "requiredActions", "username", "email")
        assert [after[name] for name in kept] == [before[name] for name in kept]
        assert after["attributes"]["locale"] == ["en"]
        member = await stack.member(email)
        assert member is not None and member["roles"] == ["approver"]

    with_stack(admin, mailbox, scenario)


def test_a_role_change_reaches_the_next_token(migrated: str, admin: Any, mailbox: Any) -> None:  # noqa: ANN401, F811
    async def scenario(stack: Stack) -> None:
        email = address()
        user, tokens = await stack.joined(email, "viewer")
        member = await stack.member(email)
        assert member is not None
        path = f"/v1/members/{member['id']}"
        tag = (await stack.http.get(path, headers=stack.me)).headers["etag"]
        body = {"roles": ["approver", "viewer"]}
        unguarded = await stack.http.put(f"{path}/roles", json=body, headers=stack.me)
        assert unguarded.status_code == 428
        change = await stack.http.put(f"{path}/roles", json=body, headers={**stack.me, "If-Match": tag})
        assert (await stack.ended(change))["status"] == "done"
        stale = await stack.http.put(f"{path}/roles", json=body, headers={**stack.me, "If-Match": tag})
        assert (stale.status_code, stale.json()["code"]) == (412, "precondition_failed")

        assert (await asyncio.to_thread(refresh, tokens)).status_code == 400  # the sessions ended
        login = await asyncio.to_thread(support.browser_login, user)
        assert login.tokens is not None and roles_of(login.tokens["access_token"]) == {"approver", "viewer"}

    with_stack(admin, mailbox, scenario)


def test_a_removed_member_gets_no_new_token_for_the_tenant(migrated: str, admin: Any, mailbox: Any) -> None:  # noqa: ANN401, F811
    async def scenario(stack: Stack) -> None:
        email = address()
        user, tokens = await stack.joined(email, "viewer")
        member = await stack.member(email)
        assert member is not None
        removed = await stack.http.delete(f"/v1/members/{member['id']}", headers=stack.me)
        assert (await stack.ended(removed))["status"] == "done"

        assert (await asyncio.to_thread(refresh, tokens)).status_code == 400  # the refresh token ends at once
        login = await asyncio.to_thread(support.browser_login, user)  # the account stays, outside every tenant
        if login.tokens is not None:
            denied = await stack.http.get("/v1/me", headers=bearer(login.tokens["access_token"]))
            assert denied.status_code == 401
        assert await stack.member(email) is None
        assert stack.keycloak.get(f"/users/{user.id}")["enabled"] is True

        # Invited again, they hold nothing of what they had until they accept.
        assert (await stack.invite(email, "contributor"))["status"] == "done"
        login = await asyncio.to_thread(support.browser_login, user)
        assert login.tokens is not None and roles_of(login.tokens["access_token"]) == set()

    with_stack(admin, mailbox, scenario)


def test_a_cancelled_or_expired_invitation_grants_nothing(migrated: str, admin: Any, mailbox: Any) -> None:  # noqa: ANN401, F811
    async def scenario(stack: Stack) -> None:
        expired, cancelled = address(), address()
        await stack.invite(expired, "tenant-admin")
        await stack.invite(cancelled, "tenant-admin")
        _, late = await stack.set_up(expired)
        _, gone = await stack.set_up(cancelled)

        settings = load_settings(local_database_role=IDENTITY)
        engine = create_database_engine(settings)
        async with UnitOfWork(engine).transaction(operator_context(stack.tenant.id)) as connection:
            await connection.execute(
                text("UPDATE tenancy.members SET expires_at = now() - interval '1 minute' WHERE email = :email"),
                {"email": expired},
            )
        await engine.dispose()
        member = await stack.member(cancelled)
        assert member is not None
        await stack.ended(await stack.http.delete(f"/v1/members/{member['id']}", headers=stack.me))

        for tokens in (late, gone):
            refused = await stack.http.post("/v1/invitations:accept", headers=bearer(tokens["access_token"]))
            assert (refused.status_code, refused.json()["code"]) == (404, "invitation_not_found")
        assert roles_of((await asyncio.to_thread(refresh, late)).json()["access_token"]) == set()

    with_stack(admin, mailbox, scenario)


def test_a_member_of_another_tenant_is_not_found_or_changed(migrated: str, admin: Any, mailbox: Any) -> None:  # noqa: ANN401, F811
    async def scenario(stack: Stack) -> None:
        other, other_organization = await asyncio.to_thread(new_tenant, admin)
        theirs = await asyncio.to_thread(admin.user, other_organization, roles=("viewer",))
        async with operator() as (work, directory):
            synced = await tenancy.sync_members(work, operator_context(other.id), actor=SYNC, directory=directory)
            assert synced.members == 1
            async with work.transaction(operator_context(other.id)) as connection:
                member_id = (await connection.execute(text("SELECT id FROM tenancy.members"))).scalar_one()

        path = f"/v1/members/{member_id}"
        any_version = {**stack.me, "If-Match": "*"}
        assert (await stack.http.get(path, headers=stack.me)).status_code == 404
        put = await stack.http.put(f"{path}/roles", json={"roles": ["tenant-admin"]}, headers=any_version)
        assert put.status_code == 404
        assert (await stack.http.delete(path, headers=stack.me)).status_code == 404

        # Their address: refused, without saying that it has an account elsewhere.
        change = await stack.invite(theirs.email, "tenant-admin")
        assert (change["status"], change["error_code"]) == ("failed", "invitation_not_possible")
        login = await asyncio.to_thread(support.browser_login, theirs)
        assert login.tokens is not None and roles_of(login.tokens["access_token"]) == {"viewer"}
        assert not [event for event in await stack.events() if theirs.email in str(event)]

    with_stack(admin, mailbox, scenario)


def test_an_address_that_is_another_accounts_name_is_refused(migrated: str, admin: Any, mailbox: Any) -> None:  # noqa: ANN401, F811
    async def scenario(stack: Stack) -> None:
        name = address()
        admin.user(username=name)  # its own address is another one
        change = await stack.invite(name)
        assert (change["status"], change["error_code"]) == ("failed", "invitation_not_possible")

    with_stack(admin, mailbox, scenario)


def test_nobody_changes_or_removes_themselves_and_only_an_admin_manages(
    migrated: str,
    admin: Any,  # noqa: ANN401, F811
    mailbox: Any,  # noqa: ANN401
) -> None:
    async def scenario(stack: Stack) -> None:
        async with operator() as (work, directory):
            await tenancy.sync_members(work, operator_context(stack.tenant.id), actor=SYNC, directory=directory)
        mine = await stack.member(stack.admin_user.email)
        assert mine is not None and mine["roles"] == ["tenant-admin"]
        path = f"/v1/members/{mine['id']}"
        any_version = {**stack.me, "If-Match": "*"}
        for refused in (
            await stack.http.put(f"{path}/roles", json={"roles": ["viewer"]}, headers=any_version),
            await stack.http.delete(path, headers=stack.me),
        ):
            assert (refused.status_code, refused.json()["code"]) == (409, "own_membership")

        planner = await asyncio.to_thread(admin.user, stack.organization_id, roles=("planning-admin",))
        login = await asyncio.to_thread(support.browser_login, planner)
        assert login.tokens is not None
        them = bearer(login.tokens["access_token"])
        body = {"email": address(), "roles": ["tenant-admin"]}
        for denied in (
            await stack.http.post("/v1/invitations", json=body, headers=them),
            await stack.http.get("/v1/members", headers=them),
            await stack.http.delete(path, headers=them),
        ):
            assert denied.status_code == 403

    with_stack(admin, mailbox, scenario)


def test_a_retried_change_applies_once(migrated: str, admin: Any, mailbox: Any) -> None:  # noqa: ANN401, F811
    async def scenario(stack: Stack) -> None:
        email = address()
        headers = {**stack.me, "Idempotency-Key": f"invite-{email}"}
        body = {"email": email, "roles": ["viewer"]}
        first, second = [await stack.http.post("/v1/invitations", json=body, headers=headers) for _ in range(2)]
        assert second.headers["idempotent-replayed"] == "true" and first.json()["id"] == second.json()["id"]
        assert (await stack.ended(first))["status"] == "done"
        for account in stack.keycloak.get("/users", email=email, exact="true"):
            stack.keycloak.track(f"/users/{account['id']}")
        invited = [event for event in await stack.events() if event.action == "member.invited"]
        assert len(invited) == 1

    with_stack(admin, mailbox, scenario)


def test_every_change_is_audited_with_who_asked_and_no_email(migrated: str, admin: Any, mailbox: Any) -> None:  # noqa: ANN401, F811
    async def scenario(stack: Stack) -> None:
        email = address()
        user, _ = await stack.joined(email, "viewer")
        member = await stack.member(email)
        assert member is not None
        path, any_version = f"/v1/members/{member['id']}", {**stack.me, "If-Match": "*"}
        await stack.ended(await stack.http.put(f"{path}/roles", json={"roles": ["approver"]}, headers=any_version))
        await stack.ended(await stack.http.delete(path, headers=stack.me))

        found = [each for each in reversed(await stack.events()) if "change_id" in each.details]
        by_action = {each.action: each for each in found}
        asked = {
            "invitation.requested": stack.admin_user.id,
            "invitation.accepted": user.id,
            "member.roles_requested": stack.admin_user.id,
            "member.removal_requested": stack.admin_user.id,
        }
        for action, who in asked.items():
            assert (by_action[action].actor_type, by_action[action].actor_id) == (audit.ActorType.USER, who), action
        made = [(each.action, each.details["change_id"]) for each in found if each.actor_type is audit.ActorType.SYSTEM]
        requested = [each.details["change_id"] for each in found if each.actor_type is audit.ActorType.USER]
        assert [action for action, _ in made] == [
            "member.invited",
            "member.roles_changed",
            "member.roles_changed",
            "member.removed",
        ]
        assert [change for _, change in made] == requested
        assert email not in str(await stack.events())

        # Nothing of the person stays in the tables either.
        async with operator() as (work, _), work.transaction(operator_context(stack.tenant.id)) as connection:
            for table in ("members", "member_changes"):
                query = text(f"SELECT count(*) FROM tenancy.{table} t WHERE t::text LIKE :email")  # noqa: S608
                assert (await connection.execute(query, {"email": f"%{email}%"})).scalar_one() == 0, table
        assert UUID(requested[0])

    with_stack(admin, mailbox, scenario)


def test_the_members_client_holds_only_organization_and_user_roles(admin: Any) -> None:  # noqa: ANN401, F811
    client = admin.client("horizon-members")
    assert (client["publicClient"], client["serviceAccountsEnabled"], client["fullScopeAllowed"]) == (
        False,
        True,
        False,
    )
    assert not client["standardFlowEnabled"] and not client["directAccessGrantsEnabled"]
    account = admin.get(f"/clients/{client['id']}/service-account-user")
    management = admin.client("realm-management")
    effective = admin.get(f"/users/{account['id']}/role-mappings/clients/{management['id']}/composite")
    assert {role["name"] for role in effective} == {
        "manage-organizations",
        "view-organizations",
        "query-organizations",
        "manage-users",
        "manage-identity-providers",  # tenants' own providers (#37)
    }


def test_the_list_follows_the_real_identity_provider(migrated: str, admin: Any) -> None:  # noqa: ANN401, F811
    """A member of the customer's own provider, and a user disabled and one removed in the console (issue #511), read by
    each of the two clients that may: the worker's and the operator's."""
    tenant, organization_id = new_tenant(admin)
    organization = admin.get(f"/organizations/{organization_id}")
    organization["domains"] = [{"name": f"{organization['alias']}.example.test"}]
    admin._http.put(f"/organizations/{organization_id}", json=organization).raise_for_status()
    alias = admin.identity_provider(organization_id)
    stays, leaves = (admin.user(organization_id, roles=("viewer",)) for _ in range(2))

    async def sync(*, as_worker: bool) -> tuple[tenancy.Synced, dict[str, tuple[str, list[str]]]]:
        async with operator(changes_roles=as_worker) as (work, directory):
            synced = await tenancy.sync_members(work, operator_context(tenant.id), actor=SYNC, directory=directory)
            async with work.transaction(operator_context(tenant.id)) as connection:
                rows = await connection.execute(text("SELECT user_id, state, roles FROM tenancy.members"))
                return synced, {row.user_id: (row.state, list(row.roles)) for row in rows}

    synced, listed = asyncio.run(sync(as_worker=True))
    assert (synced.members, listed) == (2, {stays.id: ("active", ["viewer"]), leaves.id: ("active", ["viewer"])})

    federated = admin.customer_user(organization_id, tenant.id)
    with support.Browser() as browser:
        signed_in = browser.sign_in(federated, scope="openid organization", parameters={"kc_idp_hint": alias})
    assert signed_in.tokens is not None, signed_in.page
    came = admin.broker_user(alias, federated)
    admin._http.delete(f"/organizations/{organization_id}/members/{leaves.id}").raise_for_status()
    admin._http.put(f"/users/{stays.id}", json={"enabled": False}).raise_for_status()

    synced, listed = asyncio.run(sync(as_worker=False))
    assert (synced.members, synced.corrections) == (2, 3)
    assert listed == {stays.id: ("disabled", ["viewer"]), came: ("active", [])}
    assert asyncio.run(sync(as_worker=True))[0].corrections == 0
