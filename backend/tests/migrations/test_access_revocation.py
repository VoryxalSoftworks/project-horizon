"""Ending a user's access in the local Keycloak (issue #195): the operator's revocation disables the user or removes
the membership, ends every session (refresh tokens included) and records it in the tenant's audit log; the last
access token dies with its lifetime, at most 5 minutes. Run `make up` first."""

from __future__ import annotations

import asyncio
import importlib.util
import secrets
import sys
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import UUID

import httpx
import jwt
import pytest
from organizations_support import no_key

from horizon.core.database import create_database_engine
from horizon.core.db_roles import API, IDENTITY
from horizon.core.http.access_tokens import LEEWAY, AccessTokenVerifier
from horizon.core.http.errors import Unauthenticated
from horizon.core.http.pagination import PageParams
from horizon.core.operator import operator_context
from horizon.core.settings import load_settings
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit import api as audit
from horizon.modules.tenancy import api as tenancy

pytestmark = pytest.mark.integration
ACTOR = audit.Actor.operator("test")
REVOCATION_BOUND = 300  # seconds: a revoked user's API access ends within 5 minutes (08 §2)


def _support() -> ModuleType:
    path = Path(__file__).resolve().parents[1] / "core/http/keycloak_support.py"
    spec = importlib.util.spec_from_file_location("keycloak_support_for_revocation", path)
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


@asynccontextmanager
async def operator(
    role: str = IDENTITY, *, changes_roles: bool = False
) -> AsyncIterator[tuple[UnitOfWork, tenancy.KeycloakOrganizations]]:
    """The unit of work and the Keycloak adapter, as the operator's member commands have them: the provisioner's, or
    the members client's for `set-member-roles` (`changes_roles`)."""
    keycloak = tenancy.KeycloakOrganizations
    connect = keycloak.for_members if changes_roles else keycloak.from_settings
    settings = load_settings(local_database_role=role)
    engine = create_database_engine(settings)
    try:
        async with httpx.AsyncClient(timeout=10) as http:
            yield UnitOfWork(engine), connect(settings, http)
    finally:
        await engine.dispose()


def new_tenant(admin: Any) -> tuple[tenancy.Tenant, str]:  # noqa: ANN401 - keycloak_support.Admin
    """A tenant and the id of its organization, made by tenant provisioning."""
    slug = f"t-{secrets.token_hex(5)}"

    async def create() -> tenancy.Tenant:
        async with operator(API) as (work, organizations):
            return await tenancy.create_tenant(
                work, slug=slug, name="Acme", actor=ACTOR, organizations=organizations, create_key=no_key
            )

    tenant = asyncio.run(create())
    found = admin.get("/organizations", search=slug, exact="true")
    organization_id: str = found[0]["id"]
    admin.track(f"/organizations/{organization_id}")
    return tenant, organization_id


def refresh(tokens: dict[str, str]) -> httpx.Response:
    return httpx.post(
        f"{support.ISSUER}/protocol/openid-connect/token",
        data={"grant_type": "refresh_token", "client_id": support.WEB_CLIENT, "refresh_token": tokens["refresh_token"]},
        timeout=10,
    )


def events(tenant_id: UUID) -> list[audit.Event]:
    async def read() -> list[audit.Event]:
        engine = create_database_engine(load_settings())
        try:
            found, _ = await audit.list_events(
                UnitOfWork(engine), TenantContext(tenant_id), audit.EventFilter(), PageParams(limit=50, cursor=None)
            )
            return found
        finally:
            await engine.dispose()

    return asyncio.run(read())


def deactivate(user_id: UUID) -> tenancy.Deactivation:
    async def run() -> tenancy.Deactivation:
        async with operator() as (work, directory):
            return await tenancy.deactivate_user(
                work, user_id=user_id, actor=ACTOR, directory=directory, contexts=operator_context
            )

    return asyncio.run(run())


def remove(tenant_id: UUID, user_id: UUID) -> bool:
    async def run() -> bool:
        async with operator() as (work, directory):
            return await tenancy.remove_member(
                work, operator_context(tenant_id), user_id=user_id, actor=ACTOR, directory=directory
            )

    return asyncio.run(run())


def test_deactivating_a_user_ends_refresh_sessions_and_sign_in(migrated: str, admin: Any) -> None:  # noqa: ANN401
    tenant, organization_id = new_tenant(admin)
    user = admin.user(organization_id, tenant_id=tenant.id)
    login = support.browser_login(user)
    assert login.tokens is not None and refresh(login.tokens).status_code == 200  # before: the session works
    login = support.browser_login(user)
    assert login.tokens is not None

    assert deactivate(UUID(user.id)) == tenancy.Deactivation([tenant.id], without_admin=[], unchecked=[])

    kept = admin.get(f"/users/{user.id}")
    assert kept["enabled"] is False
    assert kept["email"] == f"{user.username}@example.test"  # the partial update changed nothing else
    assert admin.get(f"/users/{user.id}/sessions") == []
    refused = refresh(login.tokens)
    assert (refused.status_code, refused.json()["error"]) == (400, "invalid_grant")
    assert support.browser_login(user).tokens is None  # no new token: the account is disabled
    (event,) = [each for each in events(tenant.id) if each.target_id == user.id]
    assert (event.action, event.actor_type, event.actor_id, event.target_type) == (
        "user.deactivated",
        audit.ActorType.OPERATOR,
        "test",
        "user",
    )


def test_removing_a_membership_ends_the_sessions_and_keeps_the_other_tenant(
    migrated: str,
    admin: Any,  # noqa: ANN401
) -> None:
    (left, left_organization), (kept, kept_organization) = new_tenant(admin), new_tenant(admin)
    user = admin.user(left_organization, kept_organization)
    login = support.browser_login(user)
    assert login.tokens is not None

    assert remove(left.id, UUID(user.id)) is True

    members = admin.get(f"/organizations/{left_organization}/members")
    assert user.id not in {member["id"] for member in members}
    assert admin.get(f"/users/{user.id}/sessions") == []
    assert refresh(login.tokens).status_code == 400
    again = support.browser_login(user)  # still enabled, and now a member of one tenant
    assert again.tokens is not None

    async def tenant_of(token: str) -> UUID:
        async with httpx.AsyncClient(timeout=5) as http:
            verifier = AccessTokenVerifier(issuer=support.ISSUER, audience="horizon-api", http=http)
            return (await verifier.verify(f"Bearer {token}")).tenant.tenant_id

    assert asyncio.run(tenant_of(again.tokens["access_token"])) == kept.id
    (event,) = [each for each in events(left.id) if each.target_id == user.id]
    assert (event.action, event.details) == ("member.removed", {"membership": "removed"})
    assert not [each for each in events(kept.id) if each.target_id == user.id]


def test_the_last_tenant_admin_is_removed_only_once_disabled(migrated: str, admin: Any) -> None:  # noqa: ANN401
    tenant, organization_id = new_tenant(admin)
    last = admin.user(organization_id, tenant_id=tenant.id, roles=("tenant-admin",))
    admin.user(organization_id, tenant_id=tenant.id)  # a viewer is no admin

    with pytest.raises(tenancy.LastTenantAdmin):
        remove(tenant.id, UUID(last.id))
    assert last.id in {member["id"] for member in admin.get(f"/organizations/{organization_id}/members")}
    assert [each for each in events(tenant.id) if each.target_id == last.id] == []

    ended = deactivate(UUID(last.id))
    assert ended == tenancy.Deactivation([tenant.id], without_admin=[tenant.id], unchecked=[])
    assert remove(tenant.id, UUID(last.id)) is True


def test_removing_a_non_member_still_ends_their_sessions(migrated: str, admin: Any) -> None:  # noqa: ANN401
    tenant, _ = new_tenant(admin)
    _, other_organization = new_tenant(admin)
    user = admin.user(other_organization)
    login = support.browser_login(user)
    assert login.tokens is not None

    assert remove(tenant.id, UUID(user.id)) is False

    assert refresh(login.tokens).status_code == 400
    (event,) = [each for each in events(tenant.id) if each.target_id == user.id]
    assert event.details == {"membership": "absent"}


def test_an_unknown_user_is_refused_and_nothing_is_audited(migrated: str, admin: Any) -> None:  # noqa: ANN401
    tenant, _ = new_tenant(admin)
    nobody = UUID(int=secrets.randbits(122) | (4 << 76) | (2 << 62))
    with pytest.raises(tenancy.UserNotFound):
        deactivate(nobody)
    with pytest.raises(tenancy.UserNotFound):
        remove(tenant.id, nobody)
    assert not [each for each in events(tenant.id) if each.target_id == str(nobody)]


def test_the_last_token_is_refused_once_it_expires(
    migrated: str,
    admin: Any,  # noqa: ANN401
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant, organization_id = new_tenant(admin)
    user = admin.user(organization_id, tenant_id=tenant.id)
    login = support.browser_login(user)
    assert login.tokens is not None
    token = login.tokens["access_token"]
    claims = jwt.decode(token, options={"verify_signature": False})
    assert claims["exp"] - claims["iat"] + LEEWAY <= REVOCATION_BOUND  # the API accepts it at most 5 minutes

    deactivate(UUID(user.id))

    async def verify() -> TenantContext:
        async with httpx.AsyncClient(timeout=5) as http:
            verifier = AccessTokenVerifier(issuer=support.ISSUER, audience="horizon-api", http=http)
            return (await verifier.verify(f"Bearer {token}")).tenant

    assert asyncio.run(verify()).tenant_id == tenant.id  # until it expires: verified locally, by design

    class Later(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Later:  # noqa: ANN401 - datetime.now's own signature
            return cls.fromtimestamp(claims["exp"] + LEEWAY + 1, tz=UTC)

    monkeypatch.setattr(jwt.api_jwt, "datetime", Later)
    with pytest.raises(Unauthenticated):
        asyncio.run(verify())
