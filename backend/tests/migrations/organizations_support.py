"""What tests create tenants with instead of the local Keycloak and a key service."""

from __future__ import annotations

import secrets
from uuid import UUID

from horizon.modules.tenancy.api import Organization, OrganizationExists


async def no_key(tenant_id: UUID) -> None:
    """Makes no key. The local key service, which these tests' settings select, has none to make."""


class InMemoryOrganizations:
    def __init__(self) -> None:
        self.by_alias: dict[str, Organization] = {}
        self.deleted: list[str] = []

    async def find(self, alias: str) -> Organization | None:
        return self.by_alias.get(alias)

    async def create(self, alias: str, tenant_id: UUID) -> Organization:
        if alias in self.by_alias:
            raise OrganizationExists
        made = Organization(secrets.token_hex(8), alias, tenant_id)
        self.by_alias[alias] = made
        return made

    async def delete(self, organization_id: str) -> None:
        for alias, organization in list(self.by_alias.items()):
            if organization.id == organization_id:
                del self.by_alias[alias]
                self.deleted.append(alias)
