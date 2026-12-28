"""tools/keycloak_local.py on a realm that already exists, with no Keycloak: an outdated one is refused, untouched."""

from __future__ import annotations

import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tools"))

import keycloak_local

from horizon.core.settings import load_settings


def test_a_realm_older_than_the_fine_grained_permissions_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, str]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.url.path.endswith("/token"):
            return httpx.Response(200, json={"access_token": "synthetic"})
        return httpx.Response(200, json={"realm": "horizon", "adminPermissionsEnabled": False})

    client = httpx.Client
    monkeypatch.setattr(
        keycloak_local.httpx,
        "Client",
        lambda **options: client(transport=httpx.MockTransport(answer), **options),
    )
    with pytest.raises(ValueError, match="older than its file"):
        keycloak_local.bootstrap(load_settings())
    assert seen[1:] == [("GET", "/admin/realms/horizon")]


def test_a_realm_that_lets_user_names_differ_from_e_mails_is_corrected(monkeypatch: pytest.MonkeyPatch) -> None:
    changed: list[tuple[str, bytes]] = []
    granted: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/token"):
            return httpx.Response(200, json={"access_token": "synthetic"})
        if request.method == "PUT":
            changed.append((request.url.path, request.content))
            return httpx.Response(204)
        if request.url.path.endswith("/clients"):
            return httpx.Response(200, json=[{"id": "synthetic"}])
        if request.url.path.endswith("/users/profile"):
            permissions = {"view": ["admin", "user"], "edit": ["admin", "user"]}
            return httpx.Response(200, json={"attributes": [{"name": "email", "permissions": permissions}]})
        if request.url.path.endswith("/executions"):
            return httpx.Response(
                200, json=[{"providerId": "idp-review-profile", "authenticationConfig": "the-review"}]
            )
        if request.url.path.endswith("/the-review"):
            return httpx.Response(200, json={"config": {"update.profile.on.first.login": "missing"}})
        if request.url.path.endswith("/service-account-user"):
            return httpx.Response(200, json={"id": "members"})
        if request.method == "POST":
            granted.append(request.url.path)
            return httpx.Response(204)
        return httpx.Response(200, json={"realm": "horizon", "adminPermissionsEnabled": True})

    client = httpx.Client
    monkeypatch.setattr(
        keycloak_local.httpx,
        "Client",
        lambda **options: client(transport=httpx.MockTransport(answer), **options),
    )
    keycloak_local.bootstrap(load_settings())
    assert changed[0] == ("/admin/realms/horizon", b'{"registrationEmailAsUsername":true}')
    # What customer SSO needs (#37): the identity worker's role, and no page to type another address in.
    assert granted == [
        "/admin/realms/horizon/users/members/role-mappings/clients/synthetic",
        "/admin/realms/horizon/clients/synthetic/scope-mappings/clients/synthetic",
    ]
    assert (changed[1][0], b'"edit":["admin"]' in changed[1][1]) == ("/admin/realms/horizon/users/profile", True)
    assert changed[2] == (
        "/admin/realms/horizon/authentication/config/the-review",
        b'{"config":{"update.profile.on.first.login":"off"}}',
    )
