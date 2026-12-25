"""tools/keycloak_local.py on a realm that already exists, with no Keycloak: an outdated one is refused, untouched."""

from __future__ import annotations

import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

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
        return httpx.Response(
            200, json={"realm": "horizon", "adminPermissionsEnabled": False}
        )

    client = httpx.Client
    monkeypatch.setattr(
        keycloak_local.httpx,
        "Client",
        lambda **options: client(transport=httpx.MockTransport(answer), **options),
    )
    with pytest.raises(ValueError, match="older than its file"):
        keycloak_local.bootstrap(load_settings())
    assert seen[1:] == [("GET", "/admin/realms/horizon")]
