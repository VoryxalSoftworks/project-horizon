"""Closing a tenant (issue #461), with no network: the reference, and the adapter's update of an organization. The
service on a real database is in tests/migrations/test_tenant_closing.py, with Keycloak in
tests/migrations/test_tenant_closing_access.py."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from horizon.modules.tenancy import api as tenancy
from horizon.modules.tenancy.domain.closing import valid_reference

ISSUER = "http://keycloak.test/realms/horizon"
SYNTHETIC = "synthetic-client-secret"  # noqa: S105 - a test value, sent to no server
STORED = {
    "id": "org-1",
    "name": "acme",
    "alias": "acme",
    "enabled": True,
    "attributes": {"tenant_id": ["01937a2b-0000-7000-8000-000000000001"], "other": ["kept"]},
    "domains": [{"name": "acme.test", "verified": True}],
}


@pytest.mark.parametrize("reference", ["REQ-2026/12#4", "a", "9" * 100])
def test_the_id_of_a_request_is_a_reference(reference: str) -> None:
    assert valid_reference(reference) == reference


@pytest.mark.parametrize("reference", ["", " ", "Maria Silva", "maria@acme.test", "-x", "9" * 101, "a\n"])
def test_a_name_or_an_address_is_no_reference(reference: str) -> None:
    with pytest.raises(tenancy.InvalidReference):
        valid_reference(reference)


def enable(stored: dict[str, Any], *, enabled: bool) -> list[dict[str, Any]]:
    """The bodies the adapter sends to replace the organization."""
    sent: list[dict[str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/token"):
            return httpx.Response(200, json={"access_token": "synthetic", "expires_in": 300})
        if request.method == "GET":
            return httpx.Response(200, json=stored)
        sent.append(json.loads(request.content))
        return httpx.Response(204)

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
            adapter = tenancy.KeycloakOrganizations(
                issuer=ISSUER, client_id="horizon-provisioner", client_secret=SYNTHETIC, http=http
            )
            await adapter.enable_organization("org-1", enabled=enabled)

    asyncio.run(run())
    return sent


def test_disabling_an_organization_keeps_the_rest_of_it() -> None:
    assert enable(STORED, enabled=False) == [{**STORED, "enabled": False}]


def test_an_organization_already_so_is_left_alone() -> None:
    assert enable(STORED, enabled=True) == []


def test_an_organization_without_its_tenant_id_is_never_replaced() -> None:
    with pytest.raises(tenancy.IdentityProviderRefused):
        enable({**STORED, "attributes": {}}, enabled=False)
