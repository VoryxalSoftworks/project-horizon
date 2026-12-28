"""A tenant's domains and its connection to its own identity provider, in Keycloak's admin API (issue #37, ADR-0032).

Only the identity worker calls it, as `horizon-members`, whose role `manage-identity-providers` it needs. Every method
can be repeated: it reads what is there and changes what differs."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import httpx

from horizon.modules.tenancy.application.organizations import IdentityProviderRefused
from horizon.modules.tenancy.application.sso_outsiders import FederatedAccount
from horizon.modules.tenancy.domain.errors import SsoDomainTaken
from horizon.modules.tenancy.domain.sso import (
    KEPT_SECRET,
    NO_GROUP,
    ROLE_MAPPER,
    Federation,
    Mapper,
    domain_filter,
    source_of,
)
from horizon.modules.tenancy.infrastructure.keycloak_organizations import KeycloakOrganizations

_INSTANCES = "/identity-provider/instances"
_PAGE = 100


class KeycloakSso(KeycloakOrganizations):
    @property
    def entity_id(self) -> str:
        """What Horizon is called by a SAML provider: the realm's address."""
        return self._token_url.removesuffix("/protocol/openid-connect/token")

    async def set_domains(self, organization_id: str, names: frozenset[str]) -> None:
        """Make these the organization's domains. Raises `SsoDomainTaken` when another organization has one."""
        path = f"/organizations/{organization_id}"
        found = self._object(await self._request("GET", path))
        listed = found.get("domains")
        held = {str(each["name"]) for each in listed} if isinstance(listed, list) else set()
        if held == names:
            return
        # An update replaces the whole organization: send back what is there.
        body = {**found, "domains": [{"name": name, "verified": True} for name in sorted(names)]}
        response = await self._request("PUT", path, json=body, allowed=(400, 409))
        if not response.is_success:
            raise SsoDomainTaken("another organization has the domain")

    async def federation_source(self, alias: str) -> tuple[str, ...] | None:
        """`Federation.source` of the connection there is."""
        found = await self._instance(alias)
        return None if found is None else source_of(str(found.get("providerId")), _config(found))

    async def has_role_rules(self, alias: str) -> bool:
        response = await self._request("GET", f"{_INSTANCES}/{alias}/mappers", allowed=(404,))
        if response.status_code == 404:
            return False
        return any(str(each.get("name")).startswith(ROLE_MAPPER) for each in self._list(response))

    async def switch_off(self, alias: str) -> None:
        found = await self._instance(alias)
        if found is not None and found.get("enabled") is True:
            await self._request("PUT", f"{_INSTANCES}/{alias}", json={**found, "enabled": False})

    async def put_federation(self, organization_id: str, wanted: Federation) -> None:
        """Make the connection this one. A connection of another protocol is
        deleted first: the caller made sure that nobody came through it. It is on only once all the rest is there."""
        found = await self._instance(wanted.alias)
        if found is not None and found.get("providerId") != wanted.protocol:
            await self._request("DELETE", f"{_INSTANCES}/{wanted.alias}", allowed=(404,))
            found = None
        if found is None:
            await self._request("POST", _INSTANCES, json=_representation(wanted, enabled=False))
        linked = await self._request("GET", f"/organizations/{organization_id}/identity-providers")
        if wanted.alias not in {each.get("alias") for each in self._list(linked)}:
            await self._request("POST", f"/organizations/{organization_id}/identity-providers", json=wanted.alias)
        await self._put_mappers(wanted)
        now = await self._instance(wanted.alias)  # with what linking it to the organization added
        kept = {} if now is None else {name: value for name, value in _config(now).items() if name.startswith("kc.org")}
        body = _representation(wanted, enabled=wanted.enabled)
        body["config"] = {**kept, **wanted.config}
        if now is not None:
            body |= {name: now[name] for name in ("internalId", "organizationId") if name in now}
        await self._request("PUT", f"{_INSTANCES}/{wanted.alias}", json=body)

    async def limit_to(self, alias: str, names: frozenset[str]) -> None:
        """Accept only these domains from now on. With none, the connection is off."""
        found = await self._instance(alias)
        if found is None:
            return
        config = _config(found)
        if config.get("filteredByClaim") == "true":
            whole = config.get("claimFilterName") == "email"
            config = {**config, "claimFilterValue": domain_filter(sorted(names), whole_address=whole)}
        if "clientSecret" in config:
            config = {**config, "clientSecret": KEPT_SECRET}
        enabled = found.get("enabled") is True and bool(names)
        await self._request("PUT", f"{_INSTANCES}/{alias}", json={**found, "config": config, "enabled": enabled})

    async def came_through(self, alias: str, *, at_most: int | None = None) -> list[FederatedAccount]:
        """The accounts that sign in through the connection, or the first `at_most`."""
        found: list[FederatedAccount] = []
        while at_most is None or len(found) < at_most:
            params = {"idpAlias": alias, "first": str(len(found)), "max": str(_PAGE)}
            page = self._list(await self._request("GET", "/users", params=params))
            found += [
                FederatedAccount(
                    UUID(str(each["id"])),
                    None if each.get("email") is None else str(each["email"]),
                    datetime.fromtimestamp(float(str(each["createdTimestamp"])) / 1000, UTC),
                )
                for each in page
            ]
            if len(page) < _PAGE:
                break
        return found[:at_most]

    async def _put_mappers(self, wanted: Federation) -> None:
        path = f"{_INSTANCES}/{wanted.alias}/mappers"
        there = {str(each.get("name")): each for each in self._list(await self._request("GET", path))}
        for mapper in wanted.mappers:
            found = there.pop(mapper.name, None)
            if found is not None and _same(found, mapper):
                continue
            body: dict[str, object] = {
                "name": mapper.name,
                "identityProviderAlias": wanted.alias,
                "identityProviderMapper": mapper.kind,
                "config": dict(mapper.config),
            }
            if found is None:
                await self._request("POST", path, json=body)
            else:
                await self._request("PUT", f"{path}/{found['id']}", json={**body, "id": found["id"]})
        for gone in there.values():  # last, so that no role is without a rule meanwhile
            await self._request("DELETE", f"{path}/{gone['id']}", allowed=(404,))

    async def _instance(self, alias: str) -> dict[str, object] | None:
        response = await self._request("GET", f"{_INSTANCES}/{alias}", allowed=(404,))
        return None if response.status_code == 404 else self._object(response)

    @staticmethod
    def _object(response: httpx.Response) -> dict[str, object]:
        found = response.json()
        if not isinstance(found, dict):
            raise IdentityProviderRefused("the identity provider answered something other than an object")
        return found

    @staticmethod
    def _list(response: httpx.Response) -> list[dict[str, object]]:
        found = response.json()
        if not isinstance(found, list) or not all(isinstance(each, dict) for each in found):
            raise IdentityProviderRefused("the identity provider answered a list request with something else")
        return found


def _config(found: dict[str, object]) -> dict[str, str]:
    config = found.get("config")
    return {str(name): str(value) for name, value in config.items()} if isinstance(config, dict) else {}


def _same(found: dict[str, object], wanted: Mapper) -> bool:
    if found.get("identityProviderMapper") != wanted.kind:
        return False
    config, value = _config(found), dict(wanted.config)
    if wanted.name.endswith(NO_GROUP):  # its group is made up anew each time: the one there does as well
        for name in ("claim.value", "attribute.value"):
            if name in config:
                value.pop(name, None)
    return all(config.get(name) == each for name, each in value.items())


def _representation(wanted: Federation, *, enabled: bool) -> dict[str, object]:
    return {
        "alias": wanted.alias,
        "providerId": wanted.protocol,
        "enabled": enabled,
        # The addresses are the tenant's: its domains are proven, and others are refused or open nothing.
        "trustEmail": True,
        "storeToken": False,
        "linkOnly": False,
        "hideOnLogin": True,
        "firstBrokerLoginFlowAlias": "horizon first broker login",
        "config": dict(wanted.config),
    }
