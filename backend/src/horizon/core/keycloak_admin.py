"""The realm's admin REST API, as the service account of the confidential client `horizon-admin` (08 §2).

The client is declared in infra/keycloak/horizon-realm.json without a secret: Keycloak makes one per
environment, and the API reads it from `HORIZON_KEYCLOAK_ADMIN_CLIENT_SECRET`. Locally `make up` sets the
synthetic one of the local defaults (tools/keycloak_local.py). Its service account holds only `view-users`,
`manage-users`, `view-clients` and `view-organizations` of `realm-management`, and its tokens carry the admin
API's audience (`kc-admin-api` scope).

Tokens come from the client credentials grant and are reused until shortly before they expire. Keycloak that
cannot be reached, or that fails, raises `IdentityUnavailable` (503); any other refusal is a deployment fault.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping
from typing import Any

import httpx

from horizon.core.http.errors import IdentityUnavailable

_EARLY = 30.0  # seconds: a token this close to expiry is replaced before use


class KeycloakAdmin:
    def __init__(self, *, issuer: str, client_id: str, client_secret: str, http: httpx.AsyncClient) -> None:
        base, separator, realm = issuer.rstrip("/").rpartition("/realms/")
        if not separator or not realm:
            raise ValueError("the issuer is {base}/realms/{realm}")
        self._token_url = f"{issuer.rstrip('/')}/protocol/openid-connect/token"
        self._admin_url = f"{base}/admin/realms/{realm}"
        self._client = (client_id, client_secret)
        self._http = http
        self._token: str | None = None
        self._expires_at = 0.0
        self._lock = asyncio.Lock()

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        json: Any = None,  # noqa: ANN401 - any JSON body the admin API takes
    ) -> httpx.Response:
        """Call `path` of the realm's admin API. Answers 2xx and 404 are returned; others raise."""
        for attempt in (1, 2):
            token = await self._access_token(renew=attempt == 2)
            try:
                response = await self._http.request(
                    method,
                    self._admin_url + path,
                    params=params,
                    json=json,
                    headers={"Authorization": f"Bearer {token}"},
                )
            except httpx.HTTPError as error:
                raise IdentityUnavailable("the identity provider could not be reached") from error
            if response.status_code == 401 and attempt == 1:
                continue  # the token was revoked or expired early: get a new one, once
            if response.status_code >= 500:
                raise IdentityUnavailable("the identity provider failed")
            if response.is_success or response.status_code == 404:
                return response
            raise RuntimeError(f"the identity provider's admin API refused {method} with {response.status_code}")
        raise AssertionError("unreachable")  # pragma: no cover

    async def _access_token(self, *, renew: bool) -> str:
        async with self._lock:
            if renew or self._token is None or time.monotonic() >= self._expires_at:
                client_id, secret = self._client
                try:
                    response = await self._http.post(
                        self._token_url,
                        data={"grant_type": "client_credentials"},
                        auth=(client_id, secret),
                    )
                except httpx.HTTPError as error:
                    raise IdentityUnavailable("the identity provider could not be reached") from error
                if response.status_code >= 500:
                    raise IdentityUnavailable("the identity provider failed")
                if not response.is_success:
                    raise RuntimeError(f"the identity provider refused the admin client ({response.status_code})")
                body = response.json()
                self._token = str(body["access_token"])
                self._expires_at = time.monotonic() + float(body.get("expires_in", 60)) - _EARLY
            return self._token
