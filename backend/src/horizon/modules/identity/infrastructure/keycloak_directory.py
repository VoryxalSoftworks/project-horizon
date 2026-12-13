"""`RoleDirectory` on Keycloak's admin API: organizations carry the tenant id in the attribute `tenant_id`, and
roles are the client roles of `horizon-api` (08 §2)."""

from __future__ import annotations

from uuid import UUID

from horizon.core.keycloak_admin import KeycloakAdmin
from horizon.core.permissions import ROLES

API_CLIENT = "horizon-api"


class KeycloakDirectory:
    def __init__(self, admin: KeycloakAdmin) -> None:
        self._admin = admin
        self._api_client: str | None = None  # the internal id of `horizon-api`
        self._roles: dict[str, object] = {}  # role name → its representation, as role mappings take it

    async def organizations_of(self, user_id: UUID) -> list[str | None] | None:
        response = await self._admin.request(
            "GET", f"/organizations/members/{user_id}/organizations", params={"briefRepresentation": "false"}
        )
        if response.status_code == 404:
            return None
        tenants: list[str | None] = []
        for organization in response.json():
            values = (organization.get("attributes") or {}).get("tenant_id") or []
            tenants.append(str(values[0]) if len(values) == 1 else None)
        return tenants

    async def roles_of(self, user_id: UUID) -> frozenset[str]:
        client = await self._client()
        response = await self._admin.request("GET", f"/users/{user_id}/role-mappings/clients/{client}")
        if response.status_code == 404:
            return frozenset()
        return frozenset(role["name"] for role in response.json() if role.get("name") in ROLES)

    async def grant(self, user_id: UUID, roles: frozenset[str]) -> None:
        await self._map("POST", user_id, roles)

    async def revoke(self, user_id: UUID, roles: frozenset[str]) -> None:
        await self._map("DELETE", user_id, roles)

    async def _map(self, method: str, user_id: UUID, roles: frozenset[str]) -> None:
        client = await self._client()
        representations = [await self._role(name) for name in sorted(roles)]
        response = await self._admin.request(
            method, f"/users/{user_id}/role-mappings/clients/{client}", json=representations
        )
        if response.status_code == 404:
            raise RuntimeError("the user or a role of the API is gone from the identity provider")

    async def _client(self) -> str:
        if self._api_client is None:
            response = await self._admin.request("GET", "/clients", params={"clientId": API_CLIENT})
            found = response.json() if response.status_code == 200 else []
            if len(found) != 1:
                raise RuntimeError(f"the realm has no client {API_CLIENT}")
            self._api_client = str(found[0]["id"])
        return self._api_client

    async def _role(self, name: str) -> object:
        if not self._roles:
            client = await self._client()
            response = await self._admin.request("GET", f"/clients/{client}/roles")
            self._roles = {role["name"]: role for role in response.json() if role.get("name") in ROLES}
        if name not in self._roles:
            raise RuntimeError(f"the realm has no role {name} of {API_CLIENT}")
        return self._roles[name]
