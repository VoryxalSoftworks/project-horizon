"""Changing a member's roles (issue #12), with no network: what the service refuses and undoes, and the Keycloak
adapter's calls. The local Keycloak and the audit log are in tests/migrations/test_member_roles.py."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest

from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor
from horizon.modules.tenancy.application import member_roles
from horizon.modules.tenancy.application.organizations import Account, IdentityProviderRefused, Organization
from horizon.modules.tenancy.domain.errors import IdentityProviderUnavailable, MemberNotFound, RolesShared
from horizon.modules.tenancy.infrastructure.keycloak_organizations import ROLES_CLIENT_ID, KeycloakOrganizations

ISSUER = "http://keycloak.test/realms/horizon"
USER = UUID("01937a2b-0000-7000-8000-0000000000aa")
TENANT_A = UUID("01937a2b-0000-7000-8000-000000000001")
TENANT_B = UUID("01937a2b-0000-7000-8000-000000000002")
A, B = Organization("kc-a", "a", TENANT_A), Organization("kc-b", "b", TENANT_B)
SYNTHETIC = "synthetic-client-secret"  # noqa: S105 - a test value, sent to no server
ACTOR = Actor.operator("test")
REALM = Path(__file__).resolve().parents[6] / "infra" / "keycloak" / "horizon-realm.json"


class Directory:
    """In memory. `fail` names calls that raise: before they take effect, or after for `<call>:applied`."""

    def __init__(self, *organizations: Organization, roles: tuple[str, ...] = ("viewer", "contributor")) -> None:
        self.organizations = list(organizations)
        self.roles = set(roles)
        self.fail: list[str] = []
        self.calls: list[str] = []

    def _call(self, name: str) -> None:
        self.calls.append(name)
        self._failing(name)

    def _failing(self, name: str) -> None:
        if name in self.fail:
            self.fail.remove(name)
            raise IdentityProviderUnavailable(f"{name} failed")

    async def organizations_of(self, user_id: UUID) -> list[Organization]:
        return self.organizations

    async def is_federated(self, user_id: UUID) -> bool:
        return False

    async def roles_of(self, user_id: UUID) -> frozenset[str]:
        return frozenset(self.roles)

    async def get_account(self, user_id: UUID) -> Account:
        return Account(user_id, None, enabled=True)

    async def members_of(self, organization_id: str) -> list[Account]:
        return [Account(USER, None, enabled=True)]

    async def grant_roles(self, user_id: UUID, roles: frozenset[str]) -> None:
        self._call("grant")
        self.roles |= roles
        self._failing("grant:applied")

    async def revoke_roles(self, user_id: UUID, roles: frozenset[str]) -> None:
        self._call("revoke")
        self.roles -= roles

    async def end_sessions(self, user_id: UUID) -> None:
        self._call("end_sessions")


class Work:
    """A unit of work with no database: it holds the events of the transactions that committed."""

    def __init__(self) -> None:
        self.committed: list[Any] = []
        self.fail_commit = False
        self.after_transaction: Callable[[], None] = lambda: None  # runs once the lock is released

    @asynccontextmanager
    async def transaction(self, context: TenantContext) -> AsyncIterator[list[Any]]:
        events: list[Any] = []
        try:
            yield events
            if self.fail_commit:
                raise ConnectionError("the commit failed")
            self.committed += [(context.tenant_id, *event) for event in events]
        finally:
            self.after_transaction()


@pytest.fixture
def work(monkeypatch: pytest.MonkeyPatch) -> Work:
    async def record(
        connection: list[Any], tenant_id: UUID, actor: Actor, action: str, *, target: object, details: Any
    ) -> None:
        assert actor == ACTOR and target == ("user", USER)
        connection.append((action, details))

    async def lock(connection: object, user_id: UUID, *, idle_seconds: int) -> None:
        assert user_id == USER and idle_seconds > 2 * member_roles.CHANGE_SECONDS

    async def listed(connection: list[Any], user_id: str, roles: frozenset[str]) -> None:
        assert user_id == str(USER)

    monkeypatch.setattr(member_roles, "record", record)
    monkeypatch.setattr(member_roles, "write_granted_roles", listed)

    async def lock_admins(connection: object, tenant_id: UUID, *, idle_seconds: int) -> None:
        assert tenant_id == TENANT_A and idle_seconds > 2 * member_roles.CHANGE_SECONDS

    monkeypatch.setattr(member_roles, "lock_user", lock)
    monkeypatch.setattr(member_roles, "lock_admins", lock_admins)
    return Work()


def change(work: Work, directory: Directory, *roles: str) -> bool:
    unit_of_work: UnitOfWork = work  # type: ignore[assignment]  # the part of it the service uses
    return asyncio.run(
        member_roles.set_member_roles(
            unit_of_work,
            TenantContext(TENANT_A),
            user_id=USER,
            roles=frozenset(roles),
            actor=ACTOR,
            directory=directory,
        )
    )


def test_a_role_change_records_the_old_and_new_roles_and_ends_the_sessions(work: Work) -> None:
    directory = Directory(A)
    assert change(work, directory, "viewer", "tenant-admin") is True
    assert directory.roles == {"viewer", "tenant-admin"}
    assert directory.calls == ["grant", "revoke", "end_sessions"]
    details = {"roles_before": "contributor,viewer", "roles_after": "tenant-admin,viewer"}
    assert work.committed == [(TENANT_A, "member.roles_changed", details)]


def test_the_same_roles_again_change_nothing_but_end_the_sessions_and_are_recorded(work: Work) -> None:
    directory = Directory(A)
    assert change(work, directory, "viewer", "contributor") is False
    assert directory.calls == ["end_sessions"]
    details = {"roles_before": "contributor,viewer", "roles_after": "contributor,viewer"}
    assert work.committed == [(TENANT_A, "member.roles_changed", details)]


@pytest.mark.parametrize(
    ("organizations", "error"),
    [
        ((B,), MemberNotFound),
        ((), MemberNotFound),
        ((A, B), RolesShared),
        ((A, Organization("kc-x", "x", None)), RolesShared),
    ],
    ids=["another tenant's", "no tenant's", "of two tenants", "of an organization with no tenant"],
)
def test_only_a_member_of_this_tenant_alone_is_changed(
    work: Work, organizations: tuple[Organization, ...], error: type[Exception]
) -> None:
    directory = Directory(*organizations)
    with pytest.raises(error):
        change(work, directory, "tenant-admin")
    assert directory.calls == [] and work.committed == []


@pytest.mark.parametrize("roles", [(), ("superuser",), ("viewer", "superuser")])
def test_only_roles_of_the_matrix_are_given(work: Work, roles: tuple[str, ...]) -> None:
    directory = Directory(A)
    with pytest.raises(ValueError, match="permission matrix"):
        change(work, directory, *roles)
    assert directory.calls == [] and work.committed == []


@pytest.mark.parametrize("failing", ["grant", "grant:applied", "revoke", "end_sessions"])
def test_a_change_that_fails_is_undone_and_leaves_no_event(work: Work, failing: str) -> None:
    directory = Directory(A)
    directory.fail = [failing]
    with pytest.raises(IdentityProviderUnavailable):
        change(work, directory, "viewer", "approver")
    assert directory.roles == {"viewer", "contributor"} and work.committed == []


def test_a_change_that_takes_too_long_is_undone_while_the_lock_is_held(
    work: Work, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    directory = Directory(A)
    monkeypatch.setattr(member_roles, "CHANGE_SECONDS", 0.05)

    async def hang(user_id: UUID) -> None:
        await asyncio.sleep(30)

    monkeypatch.setattr(directory, "end_sessions", hang)
    with pytest.raises(IdentityProviderUnavailable, match="too long"):
        change(work, directory, "viewer", "approver")
    assert directory.roles == {"viewer", "contributor"} and work.committed == []
    assert [each.name for each in caplog.records if each.levelno == logging.ERROR] == ["horizon.tenancy"]


def test_a_cancelled_change_is_undone(work: Work, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = Directory(A)

    async def cancelled(user_id: UUID) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(directory, "end_sessions", cancelled)
    with pytest.raises(asyncio.CancelledError):
        change(work, directory, "viewer", "approver")
    assert directory.roles == {"viewer", "contributor"} and work.committed == []


def test_a_failed_commit_puts_nothing_back_and_says_so(work: Work, caplog: pytest.LogCaptureFixture) -> None:
    """The commit may have reached the server, and the next command may hold the lock: undoing could contradict the
    event, or the next change. The same command again completes this one."""
    directory = Directory(A)
    work.fail_commit = True
    with caplog.at_level(logging.ERROR, logger="horizon.tenancy"), pytest.raises(ConnectionError):
        change(work, directory, "approver")
    assert directory.roles == {"approver"} and work.committed == []
    assert [each.getMessage() for each in caplog.records if each.name == "horizon.tenancy"] == [
        "member roles may differ from the audit log: run set-member-roles again"
    ]
    work.fail_commit = False
    assert change(work, directory, "approver") is False
    assert [action for _, action, _ in work.committed] == ["member.roles_changed"]


def test_a_change_that_cannot_be_undone_keeps_its_error_and_says_so(
    work: Work, caplog: pytest.LogCaptureFixture
) -> None:
    directory = Directory(A)
    directory.fail = ["end_sessions", "revoke"]
    directory.roles = {"viewer"}  # only a grant, so the undo is the first to revoke
    with (
        caplog.at_level(logging.ERROR, logger="horizon.tenancy"),
        pytest.raises(IdentityProviderUnavailable, match="end_sessions failed"),
    ):
        change(work, directory, "viewer", "approver")
    assert work.committed == []
    [logged] = [each for each in caplog.records if each.name == "horizon.tenancy"]
    assert logged.__dict__["user_id"] == str(USER) and logged.__dict__["tenant_id"] == str(TENANT_A)


def test_the_same_command_completes_a_change_that_could_not_be_undone(work: Work) -> None:
    directory = Directory(A, roles=("viewer",))
    directory.fail = ["end_sessions", "revoke"]
    with pytest.raises(IdentityProviderUnavailable):
        change(work, directory, "viewer", "tenant-admin")
    assert directory.roles == {"viewer", "tenant-admin"} and work.committed == []  # a change with no event

    directory.calls.clear()
    assert change(work, directory, "viewer", "tenant-admin") is False
    assert directory.calls == ["end_sessions"]  # so the new role needs a new sign-in, with its second factor
    assert [action for _, action, _ in work.committed] == ["member.roles_changed"]


@pytest.mark.parametrize("failing", ["end_sessions", "commit"])
def test_a_failed_change_never_undoes_the_one_that_follows_it(work: Work, failing: str) -> None:
    """The next command waits for the lock, so it runs as soon as the failed one's transaction ends."""
    directory = Directory(A, roles=("viewer",))
    directory.fail = [failing]
    work.fail_commit = failing == "commit"

    def next_command() -> None:
        directory.roles = {"approver"}

    work.after_transaction = next_command
    with pytest.raises((IdentityProviderUnavailable, ConnectionError)):
        change(work, directory, "planning-admin")
    assert directory.roles == {"approver"}


def keycloak(handler: Callable[[httpx.Request], httpx.Response]) -> KeycloakOrganizations:
    def route(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/protocol/openid-connect/token"):
            return httpx.Response(200, json={"access_token": "token-1", "expires_in": 300})
        return handler(request)

    http = httpx.AsyncClient(transport=httpx.MockTransport(route))
    return KeycloakOrganizations(issuer=ISSUER, client_id="horizon-provisioner", client_secret=SYNTHETIC, http=http)


def test_the_adapter_maps_the_roles_of_the_api_client() -> None:
    seen: list[tuple[str, str, Any]] = []
    base = f"/admin/realms/horizon/users/{USER}/role-mappings/clients/{ROLES_CLIENT_ID}"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            available = request.url.path == f"{base}/available"
            names = ["approver", "tenant-admin"] if available else ["viewer", "not-ours"]
            return httpx.Response(200, json=[{"id": f"id-{name}", "name": name} for name in names])
        seen.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(204)

    adapter = keycloak(handler)

    async def scenario() -> frozenset[str]:
        await adapter.grant_roles(USER, frozenset({"approver"}))
        await adapter.revoke_roles(USER, frozenset({"viewer"}))
        return await adapter.roles_of(USER)

    assert asyncio.run(scenario()) == {"viewer"}  # only roles of the matrix
    assert seen == [
        ("POST", base, [{"id": "id-approver", "name": "approver"}]),
        ("DELETE", base, [{"id": "id-viewer", "name": "viewer"}]),
    ]


@pytest.mark.parametrize("answer", [httpx.Response(404), httpx.Response(200, json=[])], ids=["client", "role"])
def test_a_realm_without_the_client_or_the_role_is_a_deployment_fault(answer: httpx.Response) -> None:
    with pytest.raises(IdentityProviderRefused, match="re-import"):
        asyncio.run(keycloak(lambda _: answer).grant_roles(USER, frozenset({"approver"})))


def test_the_realm_file_fixes_the_api_clients_id() -> None:
    realm = json.loads(REALM.read_text(encoding="utf-8"))
    assert [each["id"] for each in realm["clients"] if each["clientId"] == "horizon-api"] == [ROLES_CLIENT_ID]
