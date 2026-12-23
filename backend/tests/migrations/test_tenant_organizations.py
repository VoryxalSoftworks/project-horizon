"""The tenant's organization in the local Keycloak (issue #192): made by tenant provisioning as the realm's client
`horizon-provisioner`, found again on a retry, and the tenant a member signs in to. Run `make up` first."""

from __future__ import annotations

import asyncio
import importlib.util
import secrets
import sys
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import UUID

import httpx
import pytest
from organizations_support import no_key

from horizon.core.database import create_database_engine
from horizon.core.http.access_tokens import AccessTokenVerifier
from horizon.core.settings import load_settings
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit import api as audit
from horizon.modules.tenancy import api as tenancy

pytestmark = pytest.mark.integration
ACTOR = audit.Actor.operator("test")


def _support() -> ModuleType:
    path = Path(__file__).resolve().parents[1] / "core/http/keycloak_support.py"
    spec = importlib.util.spec_from_file_location("keycloak_support_for_tenants", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # its dataclasses look their module up
    spec.loader.exec_module(module)
    return module


support = _support()


@pytest.fixture(scope="module")
def admin(local_keycloak: None) -> Iterator[Any]:
    keycloak = support.Admin()
    yield keycloak
    keycloak.close()


def slug() -> str:
    return f"t-{secrets.token_hex(5)}"


@asynccontextmanager
async def provisioning(
    admin: Any,  # noqa: ANN401 - keycloak_support.Admin, loaded by path
) -> AsyncIterator[tuple[UnitOfWork, tenancy.KeycloakOrganizations]]:
    """The API's unit of work on the test's database and the provisioner's directory, as `create-tenant` has."""
    settings = load_settings()
    engine = create_database_engine(settings)
    try:
        async with httpx.AsyncClient(timeout=10) as http:
            yield UnitOfWork(engine), tenancy.KeycloakOrganizations.from_settings(settings, http)
    finally:
        await engine.dispose()


def organization(admin: Any, alias: str) -> dict[str, Any] | None:  # noqa: ANN401
    found = admin.get("/organizations", search=alias, exact="true", briefRepresentation="false")
    for each in found:
        if each["alias"] == alias:
            admin.track(f"/organizations/{each['id']}")
            return dict(each)
    return None


def test_creating_a_tenant_creates_its_organization_with_its_id(migrated: str, admin: Any) -> None:  # noqa: ANN401
    name = slug()

    async def scenario() -> tenancy.Tenant:
        async with provisioning(admin) as (work, organizations):
            return await tenancy.create_tenant(
                work, slug=name, name="Acme", actor=ACTOR, organizations=organizations, create_key=no_key
            )

    tenant = asyncio.run(scenario())
    made = organization(admin, name)
    assert made is not None
    assert (made["name"], made["alias"], made["enabled"]) == (name, name, True)
    assert made["attributes"] == {"tenant_id": [str(tenant.id)]}


def test_a_retry_finds_the_organization_and_makes_no_second_one(migrated: str, admin: Any) -> None:  # noqa: ANN401
    name = slug()

    async def scenario() -> tuple[tenancy.Tenant, tenancy.Tenant]:
        async with provisioning(admin) as (work, organizations):
            first = await tenancy.create_tenant(
                work, slug=name, name="Acme", actor=ACTOR, organizations=organizations, create_key=no_key
            )
            again = await tenancy.create_tenant(
                work, slug=name, name="Acme", actor=ACTOR, organizations=organizations, create_key=no_key
            )
            return first, again

    first, again = asyncio.run(scenario())
    assert again == first
    assert len(admin.get("/organizations", search=name, exact="true")) == 1
    organization(admin, name)


def test_the_directory_finds_by_alias_and_refuses_a_second_one(admin: Any) -> None:  # noqa: ANN401
    name = slug()
    tenant_id = UUID(int=secrets.randbits(122) | (4 << 76) | (2 << 62))  # any UUID: no tenant row is needed here

    async def scenario() -> tuple[tenancy.Organization, tenancy.Organization | None, bool]:
        async with provisioning(admin) as (_, organizations):
            made = await organizations.create(name, tenant_id)
            found = await organizations.find(name)
            try:
                await organizations.create(name, tenant_id)
            except tenancy.OrganizationExists:
                return made, found, True
            return made, found, False

    made, found, refused = asyncio.run(scenario())
    organization(admin, name)
    assert found == made == tenancy.Organization(made.id, name, tenant_id)
    assert refused


@pytest.mark.parametrize(
    "attributes",
    [{}, {"tenant_id": ["not-a-uuid"]}, {"tenant_id": [str(UUID(int=1)), str(UUID(int=2))]}],
    ids=["no tenant id", "not a UUID", "two tenant ids"],
)
def test_an_organization_that_names_no_single_tenant_is_refused(
    migrated: str,
    admin: Any,  # noqa: ANN401
    attributes: dict[str, list[str]],
) -> None:
    name = slug()
    made_elsewhere = {"name": name, "alias": name, "enabled": True, "attributes": attributes}
    admin.post("/organizations", made_elsewhere)  # by someone else, not by provisioning
    organization(admin, name)

    async def scenario() -> None:
        async with provisioning(admin) as (work, organizations):
            await tenancy.create_tenant(
                work, slug=name, name="Acme", actor=ACTOR, organizations=organizations, create_key=no_key
            )

    with pytest.raises(tenancy.OrganizationConflict):
        asyncio.run(scenario())
    assert organization(admin, name)["attributes"] == attributes  # type: ignore[index]  # left as it was


def test_the_provisioner_holds_only_organization_and_user_roles(admin: Any) -> None:  # noqa: ANN401
    client = admin.client("horizon-provisioner")
    assert (client["publicClient"], client["serviceAccountsEnabled"]) == (False, True)
    assert (client["standardFlowEnabled"], client["directAccessGrantsEnabled"], client["implicitFlowEnabled"]) == (
        False,
        False,
        False,
    )
    account = admin.get(f"/clients/{client['id']}/service-account-user")
    management = admin.client("realm-management")
    effective = admin.get(f"/users/{account['id']}/role-mappings/clients/{management['id']}/composite")
    # view-organizations includes query-organizations; manage-users is for revoking access (#195)
    assert {role["name"] for role in effective} == {
        "manage-organizations",
        "view-organizations",
        "query-organizations",
        "manage-users",
    }
    realm_roles = admin.get(f"/users/{account['id']}/role-mappings/realm/composite")
    assert not {role["name"] for role in realm_roles} & {"admin", "realm-admin", "create-realm"}


def test_the_provisioner_cannot_manage_the_realm_or_grant_admin_roles(admin: Any) -> None:  # noqa: ANN401
    settings = load_settings()
    assert settings.keycloak_provisioner_secret is not None
    base = support.KEYCLOAK + "/admin/realms/" + support.REALM
    management = admin.client("realm-management")
    realm_admin = admin.get(f"/clients/{management['id']}/roles/realm-admin")
    account = admin.get(f"/clients/{admin.client('horizon-provisioner')['id']}/service-account-user")
    with httpx.Client(timeout=10) as http:
        token = (
            http.post(
                f"{support.ISSUER}/protocol/openid-connect/token",
                data={"grant_type": "client_credentials"},
                auth=(settings.keycloak_provisioner_client_id, settings.keycloak_provisioner_secret.get_secret_value()),
            )
            .raise_for_status()
            .json()["access_token"]
        )
        headers = {"Authorization": f"Bearer {token}"}
        assert http.put(base, json={"registrationAllowed": True}, headers=headers).status_code == 403
        assert http.get(f"{base}/clients", headers=headers).status_code == 403
        granted = http.post(
            f"{base}/users/{account['id']}/role-mappings/clients/{management['id']}",
            json=[realm_admin],
            headers=headers,
        )
        assert granted.status_code == 403  # manage-users cannot hand out the realm's admin roles
        impersonated = http.post(f"{base}/users/{account['id']}/impersonation", headers=headers)
        assert impersonated.status_code == 403  # nor act as another user


def test_a_member_of_a_new_tenant_signs_in_and_the_api_binds_the_tenant(migrated: str, admin: Any) -> None:  # noqa: ANN401
    name = slug()

    async def create() -> tenancy.Tenant:
        async with provisioning(admin) as (work, organizations):
            return await tenancy.create_tenant(
                work, slug=name, name="Acme Foods", actor=ACTOR, organizations=organizations, create_key=no_key
            )

    tenant = asyncio.run(create())
    made = organization(admin, name)
    assert made is not None
    user = admin.user(made["id"], roles=("viewer",), tenant_id=tenant.id)  # the stand-in for an invitation
    login = support.browser_login(user)
    assert login.tokens is not None, "the login did not complete"

    async def bind() -> tuple[TenantContext, tenancy.Tenant]:
        async with httpx.AsyncClient(timeout=5) as http:
            verifier = AccessTokenVerifier(issuer=support.ISSUER, audience="horizon-api", http=http)
            caller = await verifier.verify(f"Bearer {login.tokens['access_token']}")
        engine = create_database_engine(load_settings())
        try:
            return caller.tenant, await tenancy.get_tenant(UnitOfWork(engine), caller.tenant)
        finally:
            await engine.dispose()

    bound, read = asyncio.run(bind())
    assert bound.tenant_id == tenant.id
    assert read == tenant
