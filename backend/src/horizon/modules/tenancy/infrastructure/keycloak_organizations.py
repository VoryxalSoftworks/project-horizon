"""The tenant's organization in Keycloak, through the realm's admin API (ADR-0011): tenant provisioning's adapter.

It is the only code that calls Keycloak's admin API. It authenticates as the realm's confidential client
`horizon-provisioner` with the client credentials grant; that client's service account holds only
`manage-organizations` and `view-organizations` of `realm-management` (infra/keycloak/horizon-realm.json). It runs
in the operator job (`horizon.entrypoints.admin`), never in api or worker pods.

Keycloak that cannot be reached, fails (5xx), times out (408) or limits the rate (429) raises
`IdentityProviderUnavailable`: a retry completes the tenant. Any other refusal, or an answer that is not the admin
API's JSON, is a deployment fault (the client, its secret, its roles or a proxy in between) and raises
`IdentityProviderRefused`.
"""

from __future__ import annotations

from collections.abc import Mapping
from uuid import UUID

import httpx

from horizon.core.settings import Settings, SettingsError
from horizon.modules.tenancy.application.organizations import (
    IdentityProviderRefused,
    Organization,
    OrganizationExists,
    tenant_id_of,
)
from horizon.modules.tenancy.domain.errors import IdentityProviderUnavailable

_FOUND_AT_MOST = 20  # organizations a search returns; the alias is unique, so one matches at most
_RETRY_LATER = frozenset({408, 429})  # answers a retry can get past, like 5xx


def _json(response: httpx.Response) -> object:
    try:
        return response.json()
    except ValueError:
        raise IdentityProviderRefused("the identity provider answered something other than JSON") from None


class KeycloakOrganizations:
    def __init__(self, *, issuer: str, client_id: str, client_secret: str, http: httpx.AsyncClient) -> None:
        base, separator, realm = issuer.rstrip("/").rpartition("/realms/")
        if not separator or not realm:
            raise ValueError("the issuer is {base}/realms/{realm}")
        self._token_url = f"{issuer.rstrip('/')}/protocol/openid-connect/token"
        self._organizations = f"{base}/admin/realms/{realm}/organizations"
        self._client = (client_id, client_secret)
        self._http = http
        self._token: str | None = None

    @classmethod
    def from_settings(cls, settings: Settings, http: httpx.AsyncClient) -> KeycloakOrganizations:
        if settings.oidc_issuer is None or settings.keycloak_provisioner_secret is None:
            raise SettingsError("set HORIZON_OIDC_ISSUER and HORIZON_KEYCLOAK_PROVISIONER_SECRET")
        return cls(
            issuer=settings.oidc_issuer,
            client_id=settings.keycloak_provisioner_client_id,
            client_secret=settings.keycloak_provisioner_secret.get_secret_value(),
            http=http,
        )

    async def find(self, alias: str) -> Organization | None:
        response = await self._request(
            "GET",
            "",
            params={"search": alias, "exact": "true", "briefRepresentation": "false", "max": str(_FOUND_AT_MOST)},
        )
        found = _json(response)
        if not isinstance(found, list):
            raise IdentityProviderRefused("the identity provider answered a search with something other than a list")
        for each in found:
            if isinstance(each, dict) and each.get("alias") == alias and isinstance(each.get("id"), str):
                return Organization(
                    each["id"], alias, tenant_id_of(each.get("attributes")), enabled=each.get("enabled") is True
                )
        return None

    async def create(self, alias: str, tenant_id: UUID) -> Organization:
        response = await self._request(
            "POST",
            "",
            json={"name": alias, "alias": alias, "enabled": True, "attributes": {"tenant_id": [str(tenant_id)]}},
            allowed=(409,),
        )
        if response.status_code == 409:
            raise OrganizationExists
        organization_id = response.headers.get("location", "").rsplit("/", 1)[-1]
        if not organization_id:
            raise IdentityProviderRefused("the identity provider made an organization without naming it")
        return Organization(organization_id, alias, tenant_id)

    async def delete(self, organization_id: str) -> None:
        await self._request("DELETE", f"/{organization_id}", allowed=(404,))

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        json: object = None,
        allowed: tuple[int, ...] = (),
    ) -> httpx.Response:
        for attempt in (1, 2):
            token = await self._access_token(renew=attempt == 2)
            try:
                response = await self._http.request(
                    method,
                    self._organizations + path,
                    params=params,
                    json=json,
                    headers={"Authorization": f"Bearer {token}"},
                )
            except httpx.HTTPError as error:
                raise IdentityProviderUnavailable("the identity provider could not be reached") from error
            if response.status_code == 401 and attempt == 1:
                continue  # the token expired or was revoked: get a new one, once
            if response.status_code >= 500 or response.status_code in _RETRY_LATER:
                raise IdentityProviderUnavailable("the identity provider failed")
            if response.is_success or response.status_code in allowed:
                return response
            raise IdentityProviderRefused(
                f"the identity provider's admin API refused {method} with {response.status_code}"
            )
        raise AssertionError("unreachable")  # pragma: no cover

    async def _access_token(self, *, renew: bool) -> str:
        if self._token is not None and not renew:
            return self._token  # one operator command makes a few calls: a token of 5 minutes or more outlives it
        try:
            response = await self._http.post(
                self._token_url, data={"grant_type": "client_credentials"}, auth=self._client
            )
        except httpx.HTTPError as error:
            raise IdentityProviderUnavailable("the identity provider could not be reached") from error
        if response.status_code >= 500 or response.status_code in _RETRY_LATER:
            raise IdentityProviderUnavailable("the identity provider failed")
        if not response.is_success:
            raise IdentityProviderRefused(
                f"the identity provider refused the provisioning client ({response.status_code})"
            )
        body = _json(response)
        token = body.get("access_token") if isinstance(body, dict) else None
        if not isinstance(token, str) or not token:
            raise IdentityProviderRefused("the identity provider's token answer has no access token")
        self._token = token
        return self._token
