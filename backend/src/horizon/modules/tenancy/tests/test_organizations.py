"""The tenant's organization: the decision of `claim_organization` and the Keycloak adapter, with no network."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from uuid import UUID

import httpx
import pytest

from horizon.core.settings import Settings, SettingsError
from horizon.modules.tenancy.application.organizations import (
    IdentityProviderRefused,
    Organization,
    OrganizationExists,
    claim_organization,
    tenant_id_of,
)
from horizon.modules.tenancy.domain.errors import IdentityProviderUnavailable, OrganizationConflict
from horizon.modules.tenancy.infrastructure.keycloak_organizations import KeycloakOrganizations

ISSUER = "http://keycloak.test/realms/horizon"
TENANT = UUID("01937a2b-0000-7000-8000-000000000001")
SYNTHETIC = "synthetic-client-secret"  # noqa: S105 - a test value, sent to no server


class Directory:
    """In memory; `taken_meanwhile` makes the first create meet a concurrent one."""

    def __init__(self, *found: Organization, taken_meanwhile: Organization | None = None) -> None:
        self.found = {each.alias: each for each in found}
        self.taken_meanwhile = taken_meanwhile
        self.created: list[str] = []

    async def find(self, alias: str) -> Organization | None:
        return self.found.get(alias)

    async def create(self, alias: str, tenant_id: UUID) -> Organization:
        if self.taken_meanwhile is not None:
            if self.taken_meanwhile.alias == alias:
                self.found[alias] = self.taken_meanwhile
            raise OrganizationExists
        self.created.append(alias)
        return Organization("new", alias, tenant_id)

    async def delete(self, organization_id: str) -> None:
        raise AssertionError("not deleted here")


def test_a_new_slug_gets_an_organization_with_a_new_tenant_id() -> None:
    directory = Directory()
    organization, created = asyncio.run(claim_organization(directory, "acme"))
    assert created and directory.created == ["acme"]
    assert organization.tenant_id is not None and organization.tenant_id.version == 7


def test_an_existing_organization_is_reused_with_its_tenant_id() -> None:
    existing = Organization("kc-1", "acme", TENANT)
    directory = Directory(existing)
    assert asyncio.run(claim_organization(directory, "acme")) == (existing, False)
    assert directory.created == []


def test_a_concurrent_creation_is_read_back() -> None:
    theirs = Organization("kc-2", "acme", TENANT)
    assert asyncio.run(claim_organization(Directory(taken_meanwhile=theirs), "acme")) == (theirs, False)


@pytest.mark.parametrize(
    "directory",
    [
        Directory(Organization("kc-1", "acme", None)),
        Directory(taken_meanwhile=Organization("kc-3", "other-alias", TENANT)),
        Directory(Organization("kc-1", "acme", TENANT, enabled=False)),
    ],
    ids=["no tenant id", "name taken by another alias", "disabled"],
)
def test_an_organization_that_is_not_the_slugs_tenant_is_refused(directory: Directory) -> None:
    with pytest.raises(OrganizationConflict):
        asyncio.run(claim_organization(directory, "acme"))


@pytest.mark.parametrize(
    ("attributes", "expected"),
    [
        ({"tenant_id": [str(TENANT)]}, TENANT),
        ({}, None),
        (None, None),
        ({"tenant_id": []}, None),
        ({"tenant_id": [str(TENANT), str(TENANT)]}, None),
        ({"tenant_id": ["not-a-uuid"]}, None),
        ({"tenant_id": [str(TENANT).upper()]}, None),
        ({"tenant_id": str(TENANT)}, None),
    ],
)
def test_the_tenant_id_is_exactly_one_canonical_uuid(attributes: object, expected: UUID | None) -> None:
    assert tenant_id_of(attributes) == expected


Handler = Callable[[httpx.Request], httpx.Response]


def keycloak(handler: Handler, tokens: list[str] | None = None) -> KeycloakOrganizations:
    """The adapter on a fake Keycloak: the token endpoint answers token-1, token-2 …, the rest goes to `handler`."""
    issued = tokens if tokens is not None else []

    def route(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/protocol/openid-connect/token"):
            assert request.headers["authorization"].startswith("Basic ")
            issued.append(f"token-{len(issued) + 1}")
            return httpx.Response(200, json={"access_token": issued[-1], "expires_in": 300})
        assert request.url.path.startswith("/admin/realms/horizon/organizations")
        return handler(request)

    http = httpx.AsyncClient(transport=httpx.MockTransport(route))
    return KeycloakOrganizations(issuer=ISSUER, client_id="horizon-provisioner", client_secret=SYNTHETIC, http=http)


def test_find_matches_the_alias_exactly_and_reads_the_tenant_id() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert dict(request.url.params) == {
            "search": "acme",
            "exact": "true",
            "briefRepresentation": "false",
            "max": "20",
        }
        return httpx.Response(
            200,
            json=[
                {"id": "kc-0", "alias": "acme-foods", "attributes": {"tenant_id": [str(UUID(int=1))]}},
                {"id": "kc-1", "alias": "acme", "enabled": True, "attributes": {"tenant_id": [str(TENANT)]}},
            ],
        )

    assert asyncio.run(keycloak(handler).find("acme")) == Organization("kc-1", "acme", TENANT)
    assert asyncio.run(keycloak(lambda _: httpx.Response(200, json=[])).find("acme")) is None


def test_create_sends_the_alias_and_tenant_id_and_reads_the_new_id() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert json.loads(request.content) == {
            "name": "acme",
            "alias": "acme",
            "enabled": True,
            "attributes": {"tenant_id": [str(TENANT)]},
        }
        return httpx.Response(201, headers={"location": f"{ISSUER}/organizations/kc-9"})

    assert asyncio.run(keycloak(handler).create("acme", TENANT)) == Organization("kc-9", "acme", TENANT)


def test_create_of_a_taken_alias_raises_organization_exists() -> None:
    with pytest.raises(OrganizationExists):
        asyncio.run(keycloak(lambda _: httpx.Response(409, json={})).create("acme", TENANT))


def test_delete_of_a_missing_organization_is_no_error() -> None:
    asyncio.run(keycloak(lambda _: httpx.Response(404)).delete("kc-1"))


def test_an_expired_token_is_renewed_once() -> None:
    tokens: list[str] = []
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["authorization"])
        return httpx.Response(401) if len(seen) == 1 else httpx.Response(200, json=[])

    asyncio.run(keycloak(handler, tokens).find("acme"))
    assert seen == ["Bearer token-1", "Bearer token-2"]


def raises_connect(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("refused", request=request)


@pytest.mark.parametrize(
    "handler",
    [lambda _: httpx.Response(503), raises_connect, lambda _: httpx.Response(429), lambda _: httpx.Response(408)],
    ids=["fails", "cannot be reached", "limits the rate", "times out"],
)
def test_a_keycloak_that_fails_is_unavailable(handler: Handler) -> None:
    with pytest.raises(IdentityProviderUnavailable):
        asyncio.run(keycloak(handler).find("acme"))


@pytest.mark.parametrize(
    ("handler", "message"),
    [
        (lambda _: httpx.Response(403), "refused GET with 403"),
        (lambda _: httpx.Response(200, text="<html>a proxy's page</html>"), "other than JSON"),
        (lambda _: httpx.Response(200, json={"organizations": []}), "other than a list"),
    ],
    ids=["refused", "not JSON", "not a list"],
)
def test_a_refusal_or_a_foreign_answer_is_a_deployment_fault(handler: Handler, message: str) -> None:
    with pytest.raises(IdentityProviderRefused, match=message):
        asyncio.run(keycloak(handler).find("acme"))


@pytest.mark.parametrize("answer", [None, True, "3", [], {"count": 3}, 3.5])
def test_a_count_that_is_no_number_is_a_deployment_fault(answer: object) -> None:
    with pytest.raises(IdentityProviderRefused):
        asyncio.run(keycloak(lambda _: httpx.Response(200, json=answer)).count_members("kc-1"))
    assert asyncio.run(keycloak(lambda _: httpx.Response(200, json=3)).count_members("kc-1")) == 3


@pytest.mark.parametrize(
    "answer",
    [httpx.Response(200, text="<html></html>"), httpx.Response(200, json={"token_type": "Bearer"})],
    ids=["not JSON", "no access token"],
)
def test_a_token_answer_without_a_token_is_a_deployment_fault(answer: httpx.Response) -> None:
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: answer))
    organizations = KeycloakOrganizations(
        issuer=ISSUER, client_id="horizon-provisioner", client_secret=SYNTHETIC, http=http
    )
    with pytest.raises(IdentityProviderRefused):
        asyncio.run(organizations.find("acme"))


def test_find_reads_whether_the_organization_is_enabled() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json=[{"id": "kc-1", "alias": "acme", "enabled": False, "attributes": {"tenant_id": [str(TENANT)]}}]
        )

    assert asyncio.run(keycloak(handler).find("acme")) == Organization("kc-1", "acme", TENANT, enabled=False)


def test_no_directory_without_the_provisioners_secret() -> None:
    settings = Settings(environment="dev", oidc_issuer="https://id.example.test/realms/horizon")
    with pytest.raises(SettingsError):
        KeycloakOrganizations.from_settings(settings, httpx.AsyncClient())


def test_no_other_code_calls_keycloaks_admin_api() -> None:
    source = Path(__file__).resolve().parents[3]  # src/horizon
    callers = sorted(
        str(path.relative_to(source)).replace("\\", "/")
        for path in source.rglob("*.py")
        if "/admin/realms" in path.read_text(encoding="utf-8") and "tests" not in path.parts
    )
    assert callers == ["modules/tenancy/infrastructure/keycloak_organizations.py"]
