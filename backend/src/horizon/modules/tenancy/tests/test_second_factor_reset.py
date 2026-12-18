"""Resetting a local account's second factor (issue #194), with no network: the order of the service's calls and
the Keycloak adapter's requests. The local Keycloak and the audit log are in
tests/migrations/test_second_factor_reset.py."""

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
from horizon.modules.tenancy.application import second_factor_reset
from horizon.modules.tenancy.application.organizations import Organization
from horizon.modules.tenancy.domain.errors import FederatedUser, IdentityProviderUnavailable, UserNotFound
from horizon.modules.tenancy.infrastructure.keycloak_organizations import KeycloakOrganizations

ISSUER = "http://keycloak.test/realms/horizon"
USER = UUID("01937a2b-0000-7000-8000-0000000000aa")
TENANT_A = UUID("01937a2b-0000-7000-8000-000000000001")
TENANT_B = UUID("01937a2b-0000-7000-8000-000000000002")
SYNTHETIC = "synthetic-client-secret"  # noqa: S105 - a test value, sent to no server
ACTOR = Actor.operator("test")


class Directory:
    """In memory; it logs every call, so a test reads their order."""

    def __init__(
        self, *organizations: Organization, removed: int = 1, federated: bool = False, fail: str | None = None
    ) -> None:
        self.organizations = list(organizations)
        self.removed = removed
        self.federated = federated
        self.fail = fail
        self.calls: list[str] = []

    def _call(self, name: str) -> None:
        self.calls.append(name)
        if name == self.fail:
            raise IdentityProviderUnavailable("the identity provider failed")

    async def organizations_of(self, user_id: UUID) -> list[Organization]:
        self._call("organizations_of")
        return self.organizations

    async def is_federated(self, user_id: UUID) -> bool:
        self._call("is_federated")
        return self.federated

    async def remove_second_factors(self, user_id: UUID) -> int:
        self._call("remove_second_factors")
        return self.removed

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

    monkeypatch.setattr(second_factor_reset, "record", record)
    return events


def reset(directory: Directory) -> tuple[Work, second_factor_reset.SecondFactorReset]:
    fake = Work()
    unit_of_work: UnitOfWork = fake  # type: ignore[assignment]  # the part of UnitOfWork the service uses
    done = asyncio.run(
        second_factor_reset.reset_second_factor(
            unit_of_work, user_id=USER, actor=ACTOR, directory=directory, contexts=TenantContext
        )
    )
    return fake, done


def test_a_reset_removes_the_factors_ends_the_sessions_then_audits_each_tenant(recorded: list[Any]) -> None:
    directory = Directory(
        Organization("kc-b", "b", TENANT_B),
        Organization("kc-a", "a", TENANT_A),
        Organization("kc-x", "x", None),
        removed=2,
    )

    fake, done = reset(directory)

    assert done == second_factor_reset.SecondFactorReset(2, [TENANT_A, TENANT_B])
    assert directory.calls == ["organizations_of", "is_federated", "remove_second_factors", "end_sessions"]
    assert fake.tenants == [TENANT_A, TENANT_B]  # an organization with no tenant id has no audit log
    assert recorded == [
        (TENANT_A, "user.second_factor_reset", {"credentials": 2}),
        (TENANT_B, "user.second_factor_reset", {"credentials": 2}),
    ]


def test_a_reset_again_removes_nothing_and_is_audited_again(recorded: list[Any]) -> None:
    _, done = reset(Directory(Organization("kc-a", "a", TENANT_A), removed=0))

    assert done.credentials == 0
    assert recorded == [(TENANT_A, "user.second_factor_reset", {"credentials": 0})]


def test_a_federated_user_is_refused_and_nothing_changes(recorded: list[Any]) -> None:
    directory = Directory(Organization("kc-a", "a", TENANT_A), federated=True)

    with pytest.raises(FederatedUser):  # their second factor is their identity provider's
        reset(directory)

    assert directory.calls == ["organizations_of", "is_federated"] and recorded == []


@pytest.mark.parametrize("step", ["remove_second_factors", "end_sessions"])
def test_a_failed_reset_records_nothing(recorded: list[Any], step: str) -> None:
    with pytest.raises(IdentityProviderUnavailable):
        reset(Directory(Organization("kc-a", "a", TENANT_A), fail=step))

    assert recorded == []


Handler = Callable[[httpx.Request], httpx.Response]


def keycloak(handler: Handler) -> KeycloakOrganizations:
    def route(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/protocol/openid-connect/token"):
            return httpx.Response(200, json={"access_token": "token-1", "expires_in": 300})
        assert request.headers["authorization"] == "Bearer token-1"
        return handler(request)

    http = httpx.AsyncClient(transport=httpx.MockTransport(route))
    return KeycloakOrganizations(issuer=ISSUER, client_id="horizon-provisioner", client_secret=SYNTHETIC, http=http)


def test_the_adapter_deletes_only_second_factor_credentials() -> None:
    credentials = [
        {"id": "c-password", "type": "password"},
        {"id": "c-otp", "type": "otp"},
        {"id": "c-key", "type": "webauthn"},
        {"id": "c-passkey", "type": "webauthn-passwordless"},
        {"id": "c-codes", "type": "recovery-authn-codes"},
    ]
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.method == "GET":
            return httpx.Response(200, json=credentials)
        return httpx.Response(204)

    assert asyncio.run(keycloak(handler).remove_second_factors(USER)) == 4

    base = f"/admin/realms/horizon/users/{USER}/credentials"
    assert seen == [
        ("GET", base),
        ("DELETE", f"{base}/c-otp"),
        ("DELETE", f"{base}/c-key"),
        ("DELETE", f"{base}/c-passkey"),
        ("DELETE", f"{base}/c-codes"),
    ]  # the password stays: the user signs in with it and enrols a new second factor


@pytest.mark.parametrize(("links", "federated"), [([], False), ([{"identityProvider": "acme-idp"}], True)])
def test_the_adapter_tells_a_federated_user_by_their_identity_provider_links(
    links: list[dict[str, str]], federated: bool
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/admin/realms/horizon/users/{USER}/federated-identity"
        return httpx.Response(200, json=links)

    assert asyncio.run(keycloak(handler).is_federated(USER)) is federated


def test_an_unknown_user_is_told_apart_from_a_fault() -> None:
    adapter = keycloak(lambda _: httpx.Response(404))
    for call in (adapter.remove_second_factors(USER), adapter.is_federated(USER)):
        with pytest.raises(UserNotFound):
            asyncio.run(call)
