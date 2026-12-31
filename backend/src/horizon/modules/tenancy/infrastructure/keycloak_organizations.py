"""The tenant's organization and its members in Keycloak, through the realm's admin API (ADR-0011): the adapter of
tenant provisioning, of access revocation, of members' roles and invitations, and of second-factor resets.

It is the only code that calls Keycloak's admin API. It authenticates with the client credentials grant as one of two
confidential clients of the realm, which both manage organizations (infra/keycloak/horizon-realm.json).
`horizon-provisioner`, in the operator job (`horizon.entrypoints.admin`) and in the provisioner, which only makes
organizations with it (`horizon.entrypoints.provisioner`), manages existing users through fine-grained
admin permissions: it creates none, resets no password and maps no role. `horizon-members`, in the identity worker
(ADR-0023) and for the operator's `set-member-roles`, holds `manage-users`. No other process holds either.

Keycloak that cannot be reached, fails (5xx), times out (408) or limits the rate (429) raises
`IdentityProviderUnavailable`: a retry completes the command. A user that does not exist raises `UserNotFound`. Any
other refusal, or an answer that is not the admin API's JSON, is a deployment fault (the client, its secret, its
roles or a proxy in between) and raises `IdentityProviderRefused`.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Self
from uuid import UUID

import httpx

from horizon.core.permissions import ROLES
from horizon.core.settings import Settings, SettingsError
from horizon.modules.tenancy.application.organizations import (
    Account,
    IdentityProviderRefused,
    Organization,
    OrganizationExists,
    tenant_id_of,
)
from horizon.modules.tenancy.domain.data_subjects import Correction
from horizon.modules.tenancy.domain.errors import (
    AddressTaken,
    IdentityProviderUnavailable,
    InvitationNotPossible,
    ManagedMember,
    OrganizationConflict,
    UserNotFound,
)
from horizon.modules.tenancy.domain.members import INVITATION_TTL

_FOUND_AT_MOST = 20  # organizations a search returns; the alias is unique, so one matches at most
# The internal id of the client `horizon-api`, whose client roles are the API's roles. The realm file fixes it: the
# adapter's clients may not, by design, list the realm's clients to look the id up.
ROLES_CLIENT_ID = "5b0f6f0e-6d0a-4c55-9a5e-0d1f2b7c1a10"
_WEB_CLIENT = "horizon-web"  # the client an invited user goes on to
_PAGE = 100  # members a request lists
_RETRY_LATER = frozenset({408, 429})  # answers a retry can get past, like 5xx
# What an account holds about its user, as an export shows it. A credential's data and key stay out.
_ACCOUNT = (
    *("id", "username", "email", "emailVerified", "firstName", "lastName", "attributes", "enabled"),
    *("createdTimestamp", "requiredActions"),
)
_ACCOUNT_PARTS = {
    "sessions": ("start", "lastAccess", "ipAddress"),
    "credentials": ("type", "userLabel", "createdDate"),
    "federated-identity": ("identityProvider", "userId", "userName"),
    "consents": ("clientId", "grantedClientScopes", "createdDate"),
}
# Credential types of a second factor: a reset deletes these and keeps the password.
_SECOND_FACTORS = frozenset({"otp", "webauthn", "webauthn-passwordless", "recovery-authn-codes"})


def _json(response: httpx.Response) -> object:
    try:
        return response.json()
    except ValueError:
        raise IdentityProviderRefused("the identity provider answered something other than JSON") from None


def _organizations(found: object) -> list[Organization]:
    if not isinstance(found, list):
        raise IdentityProviderRefused("the identity provider answered a list request with something other than a list")
    return [
        Organization(
            each["id"], each["alias"], tenant_id_of(each.get("attributes")), enabled=each.get("enabled") is True
        )
        for each in found
        if isinstance(each, dict) and isinstance(each.get("id"), str) and isinstance(each.get("alias"), str)
    ]


def _accounts(found: object) -> list[Account]:
    if not isinstance(found, list) or not all(isinstance(each, dict) and each.get("id") for each in found):
        raise IdentityProviderRefused("the identity provider answered a list request with something else")
    return [Account(UUID(each["id"]), each.get("email"), each.get("enabled") is True) for each in found]


class KeycloakOrganizations:
    def __init__(
        self,
        *,
        issuer: str,
        client_id: str,
        client_secret: str,
        http: httpx.AsyncClient,
        web_url: str | None = None,
        web_client: str = _WEB_CLIENT,
        has_roles: bool = True,
    ) -> None:
        base, separator, realm = issuer.rstrip("/").rpartition("/realms/")
        if not separator or not realm:
            raise ValueError("the issuer is {base}/realms/{realm}")
        self._token_url = f"{issuer.rstrip('/')}/protocol/openid-connect/token"
        self._admin = f"{base}/admin/realms/{realm}"
        self._client = (client_id, client_secret)
        self._http = http
        self._web_url = web_url
        self._web_client = web_client
        self._has_roles = has_roles  # whether the realm has the roles of the API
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

    @classmethod
    def for_members(cls, settings: Settings, http: httpx.AsyncClient) -> Self:
        """As the client that may map roles and create users: the identity worker's, and `set-member-roles`'s."""
        if settings.oidc_issuer is None or settings.keycloak_members_secret is None:
            raise SettingsError("set HORIZON_OIDC_ISSUER and HORIZON_KEYCLOAK_MEMBERS_SECRET")
        return cls(
            issuer=settings.oidc_issuer,
            client_id=settings.keycloak_members_client_id,
            client_secret=settings.keycloak_members_secret.get_secret_value(),
            http=http,
            web_url=settings.web_url,
        )

    @classmethod
    def for_suppliers(cls, settings: Settings, http: httpx.AsyncClient) -> Self:
        """The realm of suppliers' people (ADR-0036), which has accounts and no organization: for `find_account`,
        `create_account`, `mail_access_link` and what else is of one account. Its client reaches no other realm."""
        if settings.supplier_oidc_issuer is None or settings.keycloak_supplier_accounts_secret is None:
            raise SettingsError("set HORIZON_SUPPLIER_OIDC_ISSUER and HORIZON_KEYCLOAK_SUPPLIER_ACCOUNTS_SECRET")
        return cls(
            issuer=settings.supplier_oidc_issuer,
            client_id=settings.keycloak_supplier_accounts_client_id,
            client_secret=settings.keycloak_supplier_accounts_secret.get_secret_value(),
            http=http,
            web_url=settings.portal_url,
            web_client=settings.supplier_oidc_client_id,
            has_roles=False,
        )

    async def find(self, alias: str) -> Organization | None:
        response = await self._request(
            "GET",
            "/organizations",
            params={"search": alias, "exact": "true", "briefRepresentation": "false", "max": str(_FOUND_AT_MOST)},
        )
        return next((each for each in _organizations(_json(response)) if each.alias == alias), None)

    async def create(self, alias: str, tenant_id: UUID) -> Organization:
        response = await self._request(
            "POST",
            "/organizations",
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
        await self._request("DELETE", f"/organizations/{organization_id}", allowed=(404,))

    async def enable_organization(self, organization_id: str, *, enabled: bool) -> None:
        # An update replaces the whole organization, `tenant_id` included: send back what is there.
        found = _json(await self._request("GET", f"/organizations/{organization_id}"))
        if not isinstance(found, dict) or tenant_id_of(found.get("attributes")) is None:
            raise IdentityProviderRefused("the identity provider answered with no organization of a tenant")
        if found.get("enabled") is not enabled:
            await self._request("PUT", f"/organizations/{organization_id}", json={**found, "enabled": enabled})

    async def organization_of_tenant(self, tenant_id: UUID) -> Organization | None:
        response = await self._request(
            "GET",
            "/organizations",
            params={"q": f"tenant_id:{tenant_id}", "briefRepresentation": "false", "max": "2"},
        )
        found = [each for each in _organizations(_json(response)) if each.tenant_id == tenant_id]
        if len(found) > 1:
            raise OrganizationConflict("several organizations name this tenant")
        return found[0] if found else None

    async def organizations_of(self, user_id: UUID) -> list[Organization]:
        response = await self._request(
            "GET",
            f"/organizations/members/{user_id}/organizations",
            params={"briefRepresentation": "false"},
            allowed=(404,),
        )
        if response.status_code == 404:
            raise UserNotFound("the identity provider has no user with this id")
        return _organizations(_json(response))

    async def remove_member(self, organization_id: str, user_id: UUID) -> bool:
        member = f"/organizations/{organization_id}/members/{user_id}"
        found = await self._request("GET", member, allowed=(404,))
        if found.status_code == 404:
            return False
        membership = _json(found)
        if not isinstance(membership, dict) or membership.get("membershipType") != "UNMANAGED":
            # Keycloak deletes a managed member (one its organization's identity provider brought in) on removal,
            # which would end every tenant of the user, not this one.
            raise ManagedMember("the member came through the tenant's identity provider")
        await self._request("DELETE", member, allowed=(404,))
        return True

    async def is_managed(self, organization_id: str, user_id: UUID) -> bool:
        found = _json(await self._request("GET", f"/organizations/{organization_id}/members/{user_id}"))
        return not isinstance(found, dict) or found.get("membershipType") != "UNMANAGED"

    async def has_identity_provider(self, organization_id: str) -> bool:
        found = _json(await self._request("GET", f"/organizations/{organization_id}/identity-providers"))
        if not isinstance(found, list):
            raise IdentityProviderRefused("the identity provider answered a list request with something else")
        return bool(found)

    async def disable_user(self, user_id: UUID) -> None:
        response = await self._request("PUT", f"/users/{user_id}", json={"enabled": False}, allowed=(404,))
        if response.status_code == 404:
            raise UserNotFound("the identity provider has no user with this id")

    async def enable_user(self, user_id: UUID) -> None:
        response = await self._request("PUT", f"/users/{user_id}", json={"enabled": True}, allowed=(404,))
        if response.status_code == 404:
            raise UserNotFound("the identity provider has no user with this id")

    async def end_sessions(self, user_id: UUID) -> None:
        response = await self._request("POST", f"/users/{user_id}/logout", allowed=(404,))
        if response.status_code == 404:
            raise UserNotFound("the identity provider has no user with this id")

    async def roles_of(self, user_id: UUID) -> frozenset[str]:
        """The roles mapped to the user directly: the realm gives none through groups or composite roles."""
        return frozenset(await self._roles(user_id, "")) & ROLES if self._has_roles else frozenset()

    async def grant_roles(self, user_id: UUID, roles: frozenset[str]) -> None:
        await self._map_roles("POST", user_id, roles, await self._roles(user_id, "/available"))

    async def revoke_roles(self, user_id: UUID, roles: frozenset[str]) -> None:
        await self._map_roles("DELETE", user_id, roles, await self._roles(user_id, ""))

    async def _roles(self, user_id: UUID, which: str) -> dict[str, str]:
        """The user's roles of the API (`""`) or the ones they could be given (`"/available"`): name → id."""
        found = _json(await self._role_mappings("GET", user_id, which))
        if not isinstance(found, list):
            raise IdentityProviderRefused("the identity provider answered a list request with something else")
        return {
            each["name"]: each["id"]
            for each in found
            if isinstance(each, dict) and isinstance(each.get("name"), str) and isinstance(each.get("id"), str)
        }

    async def _map_roles(self, method: str, user_id: UUID, roles: frozenset[str], known: Mapping[str, str]) -> None:
        if roles - known.keys():
            raise IdentityProviderRefused("the realm lacks a role of the permission matrix: re-import it")
        await self._role_mappings(method, user_id, "", [{"id": known[name], "name": name} for name in sorted(roles)])

    async def _role_mappings(self, method: str, user_id: UUID, which: str, json: object = None) -> httpx.Response:
        path = f"/users/{user_id}/role-mappings/clients/{ROLES_CLIENT_ID}{which}"
        response = await self._request(method, path, json=json, allowed=(404,))
        if response.status_code == 404:  # the service found the user just before, by their organizations
            raise IdentityProviderRefused("the user is gone, or the realm's horizon-api has another id: re-import it")
        return response

    async def find_account(self, email: str) -> Account | None:
        response = await self._request("GET", "/users", params={"email": email, "exact": "true", "max": "2"})
        return next((each for each in _accounts(_json(response)) if each.email == email), None)

    async def get_account(self, user_id: UUID) -> Account:
        response = await self._request("GET", f"/users/{user_id}", allowed=(404,))
        if response.status_code == 404:
            raise UserNotFound("the identity provider has no user with this id")
        return _accounts([_json(response)])[0]

    async def create_account(self, email: str, locale: str) -> UUID:
        response = await self._request(
            "POST",
            "/users",
            json={
                "username": email,
                "email": email,
                "enabled": True,
                "attributes": {"locale": [locale]},
                "requiredActions": ["UPDATE_PASSWORD"],
            },
            allowed=(400, 409),
        )
        if response.status_code == 409:
            taken = await self._request("GET", "/users", params={"username": email, "exact": "true", "max": "2"})
            if any(each.email != email for each in _accounts(_json(taken))):  # someone else's name: no retry frees it
                raise InvitationNotPossible("the address is another account's name")
            raise IdentityProviderUnavailable("the address got an account meanwhile")  # the next attempt finds it
        if response.status_code == 400:
            raise InvitationNotPossible("the identity provider does not take this address")
        return UUID(response.headers.get("location", "").rsplit("/", 1)[-1])

    async def set_locale(self, user_id: UUID, locale: str) -> None:
        found = await self._request("GET", f"/users/{user_id}", allowed=(404,))
        user = _json(found)
        if found.status_code == 404 or not isinstance(user, dict):
            raise UserNotFound("the identity provider has no user with this id")
        # Attributes are replaced as a whole, and the profile with them, so both go back as they came. Nothing else is
        # sent: whether the account is enabled, or confirmed, may have changed since.
        profile = {name: user[name] for name in ("username", "email", "firstName", "lastName") if user.get(name)}
        attributes = {**(user.get("attributes") or {}), "locale": [locale]}
        await self._request("PUT", f"/users/{user_id}", json={**profile, "attributes": attributes})

    async def add_member(self, organization_id: str, user_id: UUID) -> None:
        await self._request("POST", f"/organizations/{organization_id}/members", json=str(user_id), allowed=(409,))

    async def mail_access_link(self, user_id: UUID) -> None:
        credentials = _json(await self._request("GET", f"/users/{user_id}/credentials"))
        held = (
            {each.get("type") for each in credentials if isinstance(each, dict)}
            if isinstance(credentials, list)
            else ()
        )
        params = {"lifespan": str(int(INVITATION_TTL.total_seconds()))}
        if self._web_url is not None:
            params |= {"client_id": self._web_client, "redirect_uri": f"{self._web_url}/"}
        actions = ["VERIFY_EMAIL"] if "password" in held else ["UPDATE_PASSWORD", "VERIFY_EMAIL"]
        await self._request("PUT", f"/users/{user_id}/execute-actions-email", params=params, json=actions)

    async def members_of(self, organization_id: str) -> list[Account]:
        found: list[Account] = []
        while True:
            response = await self._request(
                "GET",
                f"/organizations/{organization_id}/members",
                params={"first": str(len(found)), "max": str(_PAGE)},
            )
            page = _accounts(_json(response))
            found += page
            if len(page) < _PAGE:
                return found

    async def count_members(self, organization_id: str) -> int:
        count = _json(await self._request("GET", f"/organizations/{organization_id}/members/count"))
        if not isinstance(count, int) or isinstance(count, bool):
            raise IdentityProviderRefused("the identity provider answered a count with something else")
        return count

    async def is_federated(self, user_id: UUID) -> bool:
        response = await self._request("GET", f"/users/{user_id}/federated-identity", allowed=(404,))
        if response.status_code == 404:
            raise UserNotFound("the identity provider has no user with this id")
        links = _json(response)
        return isinstance(links, list) and len(links) > 0

    async def providers_of(self, user_id: UUID) -> frozenset[str]:
        links = _json(await self._request("GET", f"/users/{user_id}/federated-identity"))
        if not isinstance(links, list):
            raise IdentityProviderRefused("the identity provider answered a list request with something else")
        return frozenset(str(each["identityProvider"]) for each in links if isinstance(each, dict))

    async def has_credentials(self, user_id: UUID) -> bool:
        response = await self._request("GET", f"/users/{user_id}/credentials", allowed=(404,))
        if response.status_code == 404:
            raise UserNotFound("the identity provider has no user with this id")
        return _json(response) != []

    async def remove_second_factors(self, user_id: UUID) -> int:
        credentials = f"/users/{user_id}/credentials"
        response = await self._request("GET", credentials, allowed=(404,))
        if response.status_code == 404:
            raise UserNotFound("the identity provider has no user with this id")
        found = _json(response)
        second = [
            str(each["id"])
            for each in (found if isinstance(found, list) else [])
            if isinstance(each, dict) and each.get("type") in _SECOND_FACTORS and each.get("id")
        ]
        for credential_id in second:
            await self._request("DELETE", f"{credentials}/{credential_id}", allowed=(404,))
        return len(second)

    async def tenant_organizations(self) -> list[Organization]:
        found: list[Organization] = []
        first = 0
        while True:
            params = {"briefRepresentation": "false", "first": str(first), "max": str(_PAGE)}
            answer = _json(await self._request("GET", "/organizations", params=params))
            found += _organizations(answer)
            assert isinstance(answer, list)  # `_organizations` refused anything else
            if len(answer) < _PAGE:
                return [each for each in found if each.tenant_id is not None]
            first += _PAGE

    async def account_data(self, user_id: UUID) -> dict[str, object]:
        user = await self._user(user_id)
        data: dict[str, object] = {name: user[name] for name in _ACCOUNT if user.get(name) is not None}
        for part, shown in _ACCOUNT_PARTS.items():
            found = _json(await self._request("GET", f"/users/{user_id}/{part}"))
            if not isinstance(found, list):
                raise IdentityProviderRefused("the identity provider answered a list request with something else")
            data[part] = [{name: each[name] for name in shown if name in each} for each in found]
        data["roles"] = sorted(await self.roles_of(user_id))
        return data

    async def correct_account(self, user_id: UUID, correction: Correction) -> None:
        user = await self._user(user_id)
        # As in `set_locale`: the profile and the attributes are replaced as a whole.
        profile = {name: user[name] for name in ("username", "email", "firstName", "lastName") if user.get(name)}
        profile |= {
            name: value
            for name, value in (("firstName", correction.first_name), ("lastName", correction.last_name))
            if value is not None
        }
        if correction.email is not None and correction.email != user.get("email"):
            # The realm keeps the user name equal to the address (`registrationEmailAsUsername`). It is sent too, so
            # that a realm imported before that refuses, rather than keep the old address as the user name.
            profile |= {"email": correction.email, "username": correction.email, "emailVerified": False}
        body = {**profile, "attributes": user.get("attributes") or {}}
        response = await self._request("PUT", f"/users/{user_id}", json=body, allowed=(400, 409))
        if response.status_code == 409:
            raise AddressTaken("another account has this address")
        if response.status_code == 400:
            raise IdentityProviderRefused(
                "the identity provider does not take the correction: a value it refuses, or a realm without "
                "registrationEmailAsUsername (infra/keycloak/README.md)"
            )

    async def delete_account(self, user_id: UUID) -> None:
        await self._request("DELETE", f"/users/{user_id}", allowed=(404,))

    async def _user(self, user_id: UUID) -> dict[str, object]:
        response = await self._request("GET", f"/users/{user_id}", allowed=(404,))
        user = _json(response)
        if response.status_code == 404 or not isinstance(user, dict):
            raise UserNotFound("the identity provider has no user with this id")
        return user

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
                    self._admin + path,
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
