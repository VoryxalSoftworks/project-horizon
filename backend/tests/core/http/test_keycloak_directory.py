"""Members' organizations and roles in the local Keycloak, through the realm's admin API as the API's own
service account (`horizon-admin`, infra/keycloak). Users and organizations are synthetic and new per test."""

from __future__ import annotations

import asyncio
import importlib.util
import uuid
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from keycloak_support import Admin

from horizon.core.keycloak_admin import KeycloakAdmin
from horizon.core.settings import load_settings
from horizon.modules.identity.api import KeycloakDirectory

pytestmark = pytest.mark.integration

TOOL = Path(__file__).resolve().parents[4] / "tools/keycloak_local.py"


@pytest.fixture(scope="module")
def admin() -> Iterator[Admin]:
    keycloak = Admin()
    keycloak.ensure_realm()
    spec = importlib.util.spec_from_file_location("keycloak_local", TOOL)
    assert spec and spec.loader
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    tool.configure(load_settings())
    yield keycloak
    keycloak.close()


def with_directory(scenario: Callable[[KeycloakDirectory], Awaitable[Any]]) -> Any:  # noqa: ANN401
    settings = load_settings()
    issuer, secret = settings.oidc_issuer, settings.keycloak_admin_client_secret
    assert issuer is not None and secret is not None

    async def run() -> Any:  # noqa: ANN401
        async with httpx.AsyncClient(timeout=10) as http:
            client = KeycloakAdmin(
                issuer=issuer,
                client_id=settings.keycloak_admin_client_id,
                client_secret=secret.get_secret_value(),
                http=http,
            )
            return await scenario(KeycloakDirectory(client))

    return asyncio.run(run())


def test_a_members_organizations_name_their_tenants(admin: Admin) -> None:
    first, second = uuid.uuid4(), uuid.uuid4()
    one, two = admin.organization(first), admin.organization(second)
    member = admin.user(one)
    shared = admin.user(one, two)
    outsider = admin.user()

    async def scenario(directory: KeycloakDirectory) -> list[Any]:
        return [
            await directory.organizations_of(uuid.UUID(member.id)),
            sorted(map(str, await directory.organizations_of(uuid.UUID(shared.id)) or [])),
            await directory.organizations_of(uuid.UUID(outsider.id)),
            await directory.organizations_of(uuid.uuid4()),
        ]

    assert with_directory(scenario) == [[str(first)], sorted([str(first), str(second)]), [], None]


def test_roles_are_granted_and_revoked(admin: Admin) -> None:
    member = admin.tenant_user(roles=("viewer", "contributor"))
    user_id = uuid.UUID(member.id)

    async def scenario(directory: KeycloakDirectory) -> list[frozenset[str]]:
        before = await directory.roles_of(user_id)
        await directory.grant(user_id, frozenset({"approver", "demand-planner"}))
        await directory.revoke(user_id, frozenset({"contributor"}))
        return [before, await directory.roles_of(user_id)]

    assert with_directory(scenario) == [
        frozenset({"viewer", "contributor"}),
        frozenset({"viewer", "approver", "demand-planner"}),
    ]


def test_an_unknown_user_has_no_roles(admin: Admin) -> None:
    async def scenario(directory: KeycloakDirectory) -> frozenset[str]:
        return await directory.roles_of(uuid.uuid4())

    assert with_directory(scenario) == frozenset()
