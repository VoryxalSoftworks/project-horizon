"""Ending a user's access (issue #195), with no network: the order of the service and the Keycloak adapter's calls.
The local Keycloak and the audit log are in tests/migrations/test_access_revocation.py."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

import httpx
import pytest

from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor
from horizon.modules.tenancy.application import revocation
from horizon.modules.tenancy.application.organizations import Account, Organization
from horizon.modules.tenancy.domain.errors import (
    IdentityProviderUnavailable,
    ManagedMember,
    OrganizationConflict,
    TenantNotFound,
    UserNotFound,
)
from horizon.modules.tenancy.infrastructure.keycloak_organizations import KeycloakOrganizations

ISSUER = "http://keycloak.test/realms/horizon"
USER = UUID("01937a2b-0000-7000-8000-0000000000aa")
TENANT_A = UUID("01937a2b-0000-7000-8000-000000000001")
TENANT_B = UUID("01937a2b-0000-7000-8000-000000000002")
SYNTHETIC = "synthetic-client-secret"  # noqa: S105 - a test value, sent to no server
ACTOR = Actor.operator("test")


class Directory:
    """In memory; it logs every call, so a test reads their order."""

    def __init__(self, *organizations: Organization, member: bool = True, fail: str | None = None) -> None:
        self.organizations = list(organizations)
        self.member = member
        self.fail = fail
        self.calls: list[str] = []

    def _call(self, name: str) -> None:
        self.calls.append(name)
        if name == self.fail:
            raise IdentityProviderUnavailable("the identity provider failed")

    async def organization_of_tenant(self, tenant_id: UUID) -> Organization | None:
        self._call("organization_of_tenant")
        return next((each for each in self.organizations if each.tenant_id == tenant_id), None)

    async def organizations_of(self, user_id: UUID) -> list[Organization]:
        self._call("organizations_of")
        return self.organizations

    async def is_federated(self, user_id: UUID) -> bool:
        return False

    async def roles_of(self, user_id: UUID) -> frozenset[str]:
        return frozenset({"viewer"})

    async def get_account(self, user_id: UUID) -> Account:
        return Account(user_id, None, enabled=True)

    async def members_of(self, organization_id: str) -> list[Account]:
        raise AssertionError("asked only about a tenant admin")

    async def remove_member(self, organization_id: str, user_id: UUID) -> bool:
        self._call("remove_member")
        return self.member

    async def disable_user(self, user_id: UUID) -> None:
        self._call("disable_user")

    async def end_sessions(self, user_id: UUID) -> None:
        self._call("end_sessions")


class Work:
    """A unit of work with no database: it logs the tenant of each transaction."""

    def __init__(self) -> None:
        self.tenants: list[UUID] = []

    @asynccontextmanager
    async def transaction(self, context: TenantContext) -> AsyncIterator[object]:
        self.tenants.append(context.tenant_id)
        yield object()


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> list[tuple[UUID, str, dict[str, Any] | None]]:
    events: list[tuple[UUID, str, dict[str, Any] | None]] = []

    async def record(
        connection: object, tenant_id: UUID, actor: Actor, action: str, *, target: object, details: Any = None
    ) -> None:
        assert actor == ACTOR and target == ("user", USER)
        events.append((tenant_id, action, details))

    async def listed(connection: object, user_id: str) -> None:
        assert user_id == str(USER)

    monkeypatch.setattr(revocation, "record", record)

    async def lock(connection: object, user_id: UUID, *, idle_seconds: int) -> None:
        assert user_id == USER

    monkeypatch.setattr(revocation, "lock_user", lock)
    monkeypatch.setattr(revocation, "disable_member", listed)
    monkeypatch.setattr(revocation, "delete_member", listed)

    async def unmark(connection: object, accounts: list[str]) -> None:
        assert accounts == [str(USER)]

    monkeypatch.setattr(revocation, "clear_marks", unmark)
    return events


def work() -> tuple[Work, UnitOfWork]:
    fake = Work()
    return fake, fake  # type: ignore[return-value]  # the part of UnitOfWork the service uses


def test_deactivation_revokes_first_then_audits_each_tenant_once(recorded: list[Any]) -> None:
    directory = Directory(
        Organization("kc-b", "b", TENANT_B), Organization("kc-a", "a", TENANT_A), Organization("kc-x", "x", None)
    )
    fake, unit_of_work = work()
    done = asyncio.run(
        revocation.deactivate_user(unit_of_work, user_id=USER, actor=ACTOR, directory=directory, contexts=TenantContext)
    )
    assert done == revocation.Deactivation([TENANT_A, TENANT_B], without_admin=[], unchecked=[])
    # SCIM's mark goes in each before the account is disabled, and after. An organization with no tenant id has no log.
    assert fake.tenants == [*done.tenants, *done.tenants, *done.tenants]
    assert directory.calls == ["organizations_of", "disable_user", "end_sessions"]
    assert recorded == [(TENANT_A, "user.deactivated", None), (TENANT_B, "user.deactivated", None)]


def test_a_deactivation_waits_for_no_database(recorded: list[Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """What keeps SCIM from letting the user back in never stands in the way. When it failed, a return may have been
    made meanwhile, so the account is disabled once more."""
    directory, tried = Directory(Organization("kc-a", "a", TENANT_A)), []

    async def down(connection: object, accounts: list[str]) -> None:
        tried.append(list(directory.calls))
        raise ConnectionRefusedError

    monkeypatch.setattr(revocation, "clear_marks", down)
    _, unit_of_work = work()
    asyncio.run(
        revocation.deactivate_user(unit_of_work, user_id=USER, actor=ACTOR, directory=directory, contexts=TenantContext)
    )
    assert tried == [["organizations_of"], ["organizations_of", "disable_user", "end_sessions"]]
    assert directory.calls[1:] == ["disable_user", "end_sessions"] * 2
    assert recorded == [(TENANT_A, "user.deactivated", None)]


@pytest.mark.parametrize("step", ["disable_user", "end_sessions"])
def test_a_failed_revocation_records_nothing(recorded: list[Any], step: str) -> None:
    directory = Directory(Organization("kc-a", "a", TENANT_A), fail=step)
    _, unit_of_work = work()
    with pytest.raises(IdentityProviderUnavailable):
        asyncio.run(
            revocation.deactivate_user(
                unit_of_work, user_id=USER, actor=ACTOR, directory=directory, contexts=TenantContext
            )
        )
    assert recorded == []


@pytest.mark.parametrize(("member", "membership"), [(True, "removed"), (False, "absent")])
def test_removal_ends_the_sessions_and_audits_the_tenant(recorded: list[Any], member: bool, membership: str) -> None:
    directory = Directory(Organization("kc-a", "a", TENANT_A), member=member)
    fake, unit_of_work = work()
    removed = asyncio.run(
        revocation.remove_member(unit_of_work, TenantContext(TENANT_A), user_id=USER, actor=ACTOR, directory=directory)
    )
    assert removed is member
    assert directory.calls == ["organization_of_tenant", "organizations_of", "remove_member", "end_sessions"]
    assert fake.tenants == [TENANT_A]
    assert recorded == [(TENANT_A, "member.removed", {"membership": membership})]


def test_removal_from_a_tenant_without_an_organization_changes_nothing(recorded: list[Any]) -> None:
    directory = Directory(Organization("kc-b", "b", TENANT_B))
    _, unit_of_work = work()
    with pytest.raises(TenantNotFound):
        asyncio.run(
            revocation.remove_member(
                unit_of_work, TenantContext(TENANT_A), user_id=USER, actor=ACTOR, directory=directory
            )
        )
    assert directory.calls == ["organization_of_tenant"] and recorded == []


Handler = Callable[[httpx.Request], httpx.Response]


def keycloak(handler: Handler) -> KeycloakOrganizations:
    def route(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/protocol/openid-connect/token"):
            return httpx.Response(200, json={"access_token": "token-1", "expires_in": 300})
        assert request.headers["authorization"] == "Bearer token-1"
        return handler(request)

    http = httpx.AsyncClient(transport=httpx.MockTransport(route))
    return KeycloakOrganizations(issuer=ISSUER, client_id="horizon-provisioner", client_secret=SYNTHETIC, http=http)


def organization(organization_id: str, tenant_id: UUID | str) -> dict[str, object]:
    return {
        "id": organization_id,
        "alias": organization_id,
        "enabled": True,
        "attributes": {"tenant_id": [str(tenant_id)]},
    }


def test_the_adapter_revokes_through_the_admin_api() -> None:
    seen: list[tuple[str, str, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, request.content))
        if request.method == "GET":
            return httpx.Response(200, json={"id": str(USER), "membershipType": "UNMANAGED"})
        return httpx.Response(204)

    adapter = keycloak(handler)

    async def scenario() -> bool:
        await adapter.disable_user(USER)
        await adapter.end_sessions(USER)
        return await adapter.remove_member("kc-a", USER)

    assert asyncio.run(scenario()) is True
    base = "/admin/realms/horizon"
    assert seen == [
        ("PUT", f"{base}/users/{USER}", b'{"enabled":false}'),
        ("POST", f"{base}/users/{USER}/logout", b""),
        ("GET", f"{base}/organizations/kc-a/members/{USER}", b""),
        ("DELETE", f"{base}/organizations/kc-a/members/{USER}", b""),
    ]


@pytest.mark.parametrize("member", [{"membershipType": "MANAGED"}, {"id": str(USER)}], ids=["managed", "unknown"])
def test_a_member_the_identity_provider_brought_in_is_not_removed(member: dict[str, str]) -> None:
    methods: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        return httpx.Response(200, json=member)

    with pytest.raises(ManagedMember):  # Keycloak would delete the user, and so every tenant of theirs
        asyncio.run(keycloak(handler).remove_member("kc-a", USER))
    assert methods == ["GET"]


def test_an_unknown_user_or_membership_is_told_apart_from_a_fault() -> None:
    adapter = keycloak(lambda _: httpx.Response(404))
    for call in (adapter.disable_user(USER), adapter.end_sessions(USER), adapter.organizations_of(USER)):
        with pytest.raises(UserNotFound):
            asyncio.run(call)
    assert asyncio.run(adapter.remove_member("kc-a", USER)) is False


def test_the_tenants_organization_is_found_by_its_attribute() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert dict(request.url.params) == {"q": f"tenant_id:{TENANT_A}", "briefRepresentation": "false", "max": "2"}
        return httpx.Response(200, json=[organization("kc-a", TENANT_A), organization("kc-c", "not-a-uuid")])

    assert asyncio.run(keycloak(handler).organization_of_tenant(TENANT_A)) == Organization("kc-a", "kc-a", TENANT_A)


def test_two_organizations_of_one_tenant_are_a_conflict() -> None:
    answer = [organization("kc-a", TENANT_A), organization("kc-b", TENANT_A)]
    with pytest.raises(OrganizationConflict):
        asyncio.run(keycloak(lambda _: httpx.Response(200, json=answer)).organization_of_tenant(TENANT_A))


def test_a_users_organizations_are_read_with_their_tenant_ids() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/admin/realms/horizon/organizations/members/{USER}/organizations"
        assert dict(request.url.params) == {"briefRepresentation": "false"}
        return httpx.Response(200, json=[organization("kc-a", TENANT_A)])

    assert asyncio.run(keycloak(handler).organizations_of(USER)) == [Organization("kc-a", "kc-a", TENANT_A)]
