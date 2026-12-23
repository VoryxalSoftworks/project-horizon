"""Resetting a local account's second factor in the local Keycloak (issue #194): the operator's reset deletes the
user's OTP and WebAuthn credentials, ends their sessions and records it in each of their tenants' audit logs; the
user's next sign-in sets up a new second factor before any token. Run `make up` first."""

from __future__ import annotations

import asyncio
import importlib.util
import secrets
import sys
import uuid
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
from horizon.core.http.pagination import PageParams
from horizon.core.operator import operator_context
from horizon.core.settings import load_settings
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit import api as audit
from horizon.modules.tenancy import api as tenancy

pytestmark = pytest.mark.integration
ACTOR = audit.Actor.operator("test")


def _support() -> ModuleType:
    path = Path(__file__).resolve().parents[1] / "core/http/keycloak_support.py"
    spec = importlib.util.spec_from_file_location("keycloak_support_for_second_factor", path)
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
async def operator() -> AsyncIterator[tuple[UnitOfWork, tenancy.KeycloakOrganizations]]:
    """The unit of work and the Keycloak adapter, as the operator commands have them."""
    settings = load_settings()
    engine = create_database_engine(settings)
    try:
        async with httpx.AsyncClient(timeout=10) as http:
            yield UnitOfWork(engine), tenancy.KeycloakOrganizations.from_settings(settings, http)
    finally:
        await engine.dispose()


def new_tenant(admin: Any) -> tuple[tenancy.Tenant, str]:  # noqa: ANN401 - keycloak_support.Admin
    """A tenant and the id of its organization, made by tenant provisioning."""
    slug = f"t-{secrets.token_hex(5)}"

    async def create() -> tenancy.Tenant:
        async with operator() as (work, organizations):
            return await tenancy.create_tenant(
                work, slug=slug, name="Acme", actor=ACTOR, organizations=organizations, create_key=no_key
            )

    tenant = asyncio.run(create())
    found = admin.get("/organizations", search=slug, exact="true")
    organization_id: str = found[0]["id"]
    admin.track(f"/organizations/{organization_id}")
    return tenant, organization_id


def reset(user_id: UUID) -> tenancy.SecondFactorReset:
    async def run() -> tenancy.SecondFactorReset:
        async with operator() as (work, directory):
            return await tenancy.reset_second_factor(
                work, user_id=user_id, actor=ACTOR, directory=directory, contexts=operator_context
            )

    return asyncio.run(run())


def events(tenant_id: UUID, target: str) -> list[audit.Event]:
    async def read() -> list[audit.Event]:
        engine = create_database_engine(load_settings())
        try:
            found, _ = await audit.list_events(
                UnitOfWork(engine), TenantContext(tenant_id), audit.EventFilter(), PageParams(limit=50, cursor=None)
            )
            return [each for each in found if each.target_id == target]
        finally:
            await engine.dispose()

    return asyncio.run(read())


@pytest.mark.parametrize("second_factor", ["otp", "security key"])
def test_a_reset_makes_the_user_enrol_again_and_is_audited_in_each_tenant(
    migrated: str,
    admin: Any,  # noqa: ANN401
    second_factor: str,
) -> None:
    (first, first_organization), (second, second_organization) = new_tenant(admin), new_tenant(admin)
    user = admin.user(first_organization, second_organization, second_factor=second_factor)
    with support.Browser() as browser:
        browser.sign_in(user)  # a session, which the reset ends

    assert reset(UUID(user.id)) == tenancy.SecondFactorReset(1, sorted([first.id, second.id]))

    assert admin.credential_types(user) == ["password"]  # the password stays
    assert admin.get(f"/users/{user.id}/sessions") == []
    blocked = support.browser_login(user)
    assert blocked.tokens is None and support.asks_to_set_up_otp(blocked.page)  # no token before a new one
    assert support.browser_login(user, set_up_otp=True).tokens is not None
    for tenant in (first, second):
        (event,) = events(tenant.id, user.id)
        assert (event.action, event.actor_type, event.actor_id, event.target_type, event.details) == (
            "user.second_factor_reset",
            audit.ActorType.OPERATOR,
            "test",
            "user",
            {"credentials": 1},
        )


def test_a_federated_user_is_refused_and_nothing_is_audited(migrated: str, admin: Any) -> None:  # noqa: ANN401
    tenant, organization = new_tenant(admin)
    alias = admin.identity_provider(organization)
    federated = admin.customer_user(organization, tenant.id)
    with support.Browser() as browser:
        assert browser.sign_in(federated, parameters={"kc_idp_hint": alias}).tokens is not None
    broker_user = admin.broker_user(alias, federated)
    assert admin.get(f"/organizations/{organization}/members/{broker_user}") is not None  # a member of the tenant

    with pytest.raises(tenancy.FederatedUser):
        reset(UUID(broker_user))

    assert events(tenant.id, broker_user) == []


def test_an_unknown_user_is_refused(migrated: str, admin: Any) -> None:  # noqa: ANN401
    with pytest.raises(tenancy.UserNotFound):
        reset(uuid.uuid4())
