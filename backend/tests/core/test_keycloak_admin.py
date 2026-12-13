"""The realm's admin API client: client credentials, token reuse, and failures that are not the caller's."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import httpx
import pytest

from horizon.core.http.errors import IdentityUnavailable
from horizon.core.keycloak_admin import KeycloakAdmin

ISSUER = "http://kc.test/realms/horizon"
TOKEN_URL = f"{ISSUER}/protocol/openid-connect/token"


def admin(handler: Callable[[httpx.Request], httpx.Response]) -> tuple[KeycloakAdmin, httpx.AsyncClient]:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return KeycloakAdmin(issuer=ISSUER, client_id="horizon-admin", client_secret="s3", http=http), http  # noqa: S106 - a test value


def run(handler: Callable[[httpx.Request], httpx.Response], *paths: str) -> list[int]:
    async def scenario() -> list[int]:
        client, http = admin(handler)
        async with http:
            return [(await client.request("GET", path)).status_code for path in paths]

    return asyncio.run(scenario())


def test_the_issuer_names_the_realm() -> None:
    with pytest.raises(ValueError, match="realms"):
        KeycloakAdmin(issuer="http://kc.test/", client_id="c", client_secret="s", http=httpx.AsyncClient())  # noqa: S106


def test_a_token_is_fetched_once_and_sent_to_the_admin_api() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            seen.append("token")
            assert b"grant_type=client_credentials" in request.content
            assert request.headers["authorization"].startswith("Basic ")  # client id and secret
            return httpx.Response(200, json={"access_token": "t1", "expires_in": 300})
        seen.append(str(request.url))
        assert request.headers["authorization"] == "Bearer t1"
        return httpx.Response(200, json=[])

    assert run(handler, "/users/1", "/users/2") == [200, 200]
    assert seen == [
        "token",
        "http://kc.test/admin/realms/horizon/users/1",
        "http://kc.test/admin/realms/horizon/users/2",
    ]


def test_a_refused_token_is_renewed_once() -> None:
    tokens = iter(["old", "new"])

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            return httpx.Response(200, json={"access_token": next(tokens), "expires_in": 300})
        return httpx.Response(200 if request.headers["authorization"] == "Bearer new" else 401)

    assert run(handler, "/users/1") == [200]


def test_not_found_is_an_answer() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            return httpx.Response(200, json={"access_token": "t", "expires_in": 300})
        return httpx.Response(404)

    assert run(handler, "/users/1") == [404]


@pytest.mark.parametrize("where", ["token", "admin"])
@pytest.mark.parametrize("failure", ["unreachable", "500"])
def test_an_identity_provider_that_fails_is_unavailable(where: str, failure: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if (str(request.url) == TOKEN_URL) == (where == "token"):
            if failure == "unreachable":
                raise httpx.ConnectError("down", request=request)
            return httpx.Response(503)
        return httpx.Response(200, json={"access_token": "t", "expires_in": 300})

    with pytest.raises(IdentityUnavailable):
        run(handler, "/users/1")


def test_a_refusal_of_the_admin_client_is_a_deployment_fault() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            return httpx.Response(200, json={"access_token": "t", "expires_in": 300})
        return httpx.Response(403)

    with pytest.raises(RuntimeError, match="refused GET with 403"):
        run(handler, "/users/1")
