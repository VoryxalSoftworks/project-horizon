"""The tenant's organization in the local Keycloak (issue #192): made by tenant provisioning as the realm's client
`horizon-provisioner`, found again on a retry, and the tenant a member signs in to. Run `make up` first."""

from __future__ import annotations

import asyncio
import importlib.util
import secrets
import sys
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from console_support import console, work_as
from organizations_support import no_key

from horizon.core.database import create_database_engine
from horizon.core.db_roles import ADMIN, PROVISIONER
from horizon.core.http.access_tokens import AccessTokenVerifier
from horizon.core.settings import load_settings
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.entrypoints.provisioner import open_stores, run_due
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


def test_the_provisioner_holds_only_organization_roles(admin: Any) -> None:  # noqa: ANN401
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
    # view-organizations includes query-organizations; query-users opens the list endpoints and grants no user. What it
    # may do to users comes from the realm's fine-grained admin permissions (#307)
    assert {role["name"] for role in effective} == {
        "manage-organizations",
        "view-organizations",
        "query-organizations",
        "query-users",
        "view-identity-providers",  # whether one is linked to a tenant to erase (#462); Keycloak masks its secret
    }
    realm_roles = admin.get(f"/users/{account['id']}/role-mappings/realm/composite")
    assert not {role["name"] for role in realm_roles} & {"admin", "realm-admin", "create-realm"}


@contextmanager
def as_the_provisioner() -> Iterator[httpx.Client]:
    """The realm's admin API with the provisioner's own token."""
    settings = load_settings()
    assert settings.keycloak_provisioner_secret is not None
    with httpx.Client(base_url=f"{support.KEYCLOAK}/admin/realms/{support.REALM}", timeout=10) as http:
        answer = http.post(
            f"{support.ISSUER}/protocol/openid-connect/token",
            data={"grant_type": "client_credentials"},
            auth=(settings.keycloak_provisioner_client_id, settings.keycloak_provisioner_secret.get_secret_value()),
        ).raise_for_status()
        http.headers["Authorization"] = f"Bearer {answer.json()['access_token']}"
        yield http


def test_the_provisioner_cannot_manage_the_realm_or_grant_admin_roles(admin: Any) -> None:  # noqa: ANN401
    management = admin.client("realm-management")
    realm_admin = admin.get(f"/clients/{management['id']}/roles/realm-admin")
    account = admin.get(f"/clients/{admin.client('horizon-provisioner')['id']}/service-account-user")
    member = admin.tenant_user()
    with as_the_provisioner() as http:
        assert http.put("", json={"registrationAllowed": True}).status_code == 403
        api = admin.client("horizon-api")
        assert http.get("/clients").status_code == 403
        assert http.put(f"/clients/{api['id']}", json={**api, "enabled": True}).status_code == 403
        assert http.get(f"/clients/{admin.client('horizon-members')['id']}/client-secret").status_code == 403
        for user_id in (account["id"], member.id):
            granted = http.post(f"/users/{user_id}/role-mappings/clients/{management['id']}", json=[realm_admin])
            assert granted.status_code == 403
            assert http.post(f"/users/{user_id}/impersonation").status_code == 403


def test_the_provisioner_can_disable_a_user_end_sessions_and_remove_a_membership(admin: Any) -> None:  # noqa: ANN401
    member = admin.tenant_user()
    (organization_of_member,) = admin.get(f"/organizations/members/{member.id}/organizations")
    membership = f"/organizations/{organization_of_member['id']}/members/{member.id}"
    with as_the_provisioner() as http:
        assert http.get(membership).status_code == 200
        assert http.post(f"/users/{member.id}/logout").status_code == 204
        assert http.delete(membership).status_code == 204
        assert http.put(f"/users/{member.id}", json={"enabled": False}).status_code == 204
    assert admin.get(membership) is None
    assert admin.get(f"/users/{member.id}")["enabled"] is False


def test_the_provisioner_cannot_create_a_user(admin: Any) -> None:  # noqa: ANN401
    name = slug()
    (group,) = admin.get("/default-groups")
    user = {"username": name, "email": f"{name}@example.test", "enabled": True}
    with as_the_provisioner() as http:
        assert http.post("/users", json=user).status_code == 403
        assert http.post("/users", json={**user, "groups": [group["path"]]}).status_code == 403
        imported = http.post("/partialImport", json={"ifResourceExists": "FAIL", "users": [user]})
        assert imported.status_code == 403
    assert admin.get("/users", username=name, exact="true") == []


def test_the_provisioner_cannot_reset_a_password(admin: Any) -> None:  # noqa: ANN401
    member = admin.tenant_user()
    credentials = admin.get(f"/users/{member.id}/credentials")
    (password,) = [each["id"] for each in credentials if each["type"] == "password"]
    new = {"type": "password", "value": secrets.token_urlsafe(18), "temporary": False}
    with as_the_provisioner() as http:
        assert http.put(f"/users/{member.id}/reset-password", json=new).status_code == 403
        assert http.put(f"/users/{member.id}", json={"credentials": [new]}).status_code == 403
        assert http.delete(f"/users/{member.id}/credentials/{password}").status_code == 403
    assert support.browser_login(member).tokens is not None  # the old password still signs in


def test_the_provisioner_cannot_map_a_role_of_the_api(admin: Any) -> None:  # noqa: ANN401
    member = admin.tenant_user(roles=("viewer",))
    api = admin.client("horizon-api")["id"]
    mapped = f"/users/{member.id}/role-mappings/clients/{api}"
    held, wanted = admin.get(f"/clients/{api}/roles/viewer"), admin.get(f"/clients/{api}/roles/tenant-admin")
    with as_the_provisioner() as http:
        # It reads them: a list Keycloak filtered to nothing would read as "not the last tenant admin".
        assert [role["name"] for role in http.get(mapped).json()] == ["viewer"]
        assert http.post(mapped, json=[wanted]).status_code == 403
        assert http.request("DELETE", mapped, json=[held]).status_code == 403
        http.put(f"/users/{member.id}", json={"clientRoles": {"horizon-api": ["tenant-admin"]}})
    assert [role["name"] for role in admin.get(mapped)] == ["viewer"]


def test_the_provisioner_reaches_every_new_user_but_no_service_account(admin: Any) -> None:  # noqa: ANN401
    """The group its permissions are for is a default group: users made through the admin API, as an invitation does,
    and through a tenant's identity provider join it."""
    name, tenant_id = f"{slug()}@example.test", uuid4()
    admin.post("/users", {"username": name, "email": name, "enabled": True})
    (invited,) = admin.get("/users", username=name, exact="true")
    admin.track(f"/users/{invited['id']}")
    made = admin.organization(tenant_id)
    alias = admin.identity_provider(made)
    customer = admin.customer_user(made, tenant_id)
    with support.Browser() as browser:
        assert browser.sign_in(customer, parameters={"kc_idp_hint": alias}).tokens is not None
    federated = admin.broker_user(alias, customer)
    accounts = [
        admin.get(f"/clients/{admin.client(client)['id']}/service-account-user")["id"]
        for client in ("horizon-provisioner", "horizon-members")
    ]
    with as_the_provisioner() as http:
        for user_id in (invited["id"], federated):
            assert http.put(f"/users/{user_id}", json={"enabled": False}).status_code == 204
        for user_id in accounts:
            assert http.put(f"/users/{user_id}", json={"enabled": False}).status_code == 403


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


def test_a_request_that_stopped_after_its_organization_is_completed(
    migrated: str,
    admin: Any,  # noqa: ANN401
) -> None:
    """The provisioner's own way to Keycloak (issue #550): the process ends right after it made the organization, and
    the next attempt finds that one, with its tenant id."""
    name = slug()

    class Stopped(BaseException): ...

    async def stopped(tenant_id: UUID) -> None:
        raise Stopped

    async def scenario() -> None:
        settings = load_settings(local_database_role=PROVISIONER)
        async with console() as http, work_as(PROVISIONER) as work, open_stores(settings, work) as stores:
            asked = await http.post("/tenant-requests", json={"slug": name, "name": "Acme"})
            with pytest.raises(Stopped):
                await run_due(work, replace(stores, create_key=stopped))
            made = organization(admin, name)
            assert made is not None

            async with work_as(ADMIN) as over:  # the lease of the attempt that stopped
                async with over.engine.begin() as connection:
                    await connection.exec_driver_sql("UPDATE tenancy.tenant_requests SET leased_until = now()")
            assert await run_due(work, replace(stores, create_users=no_key)) == ["done"]
            seen = (await http.get(f"/tenant-requests/{asked.json()['id']}")).json()

        assert made["attributes"] == {"tenant_id": [seen["tenant_id"]]}
        assert len(admin.get("/organizations", search=name, exact="true")) == 1

    asyncio.run(scenario())
