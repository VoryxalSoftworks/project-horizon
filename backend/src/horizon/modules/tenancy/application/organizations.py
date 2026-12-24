"""The tenant's organization in the identity provider (ADR-0011, 08-multi-tenancy-and-security §2).

Each tenant has one organization: alias and name are the tenant's slug, and its attribute `tenant_id` holds the
tenant's id. The access token names the organization's attributes, and the API takes the request's tenant from
`tenant_id` (`horizon.core.http.access_tokens`).

The organization is made before the tenant row, so no tenant row exists without one, and it records the tenant id
of its slug: a creation that failed after it is completed by a retry with the same slug.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from horizon.core.ids import uuid7
from horizon.modules.tenancy.domain.errors import OrganizationConflict

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


@dataclass(frozen=True, slots=True)
class Organization:
    id: str  # the identity provider's id
    alias: str
    tenant_id: UUID | None  # None: the attribute is missing, repeated or not a UUID
    enabled: bool = True  # a disabled organization's members cannot sign in


@dataclass(frozen=True, slots=True)
class Account:
    """A user of the identity provider."""

    id: UUID
    email: str | None
    enabled: bool


class OrganizationExists(Exception):
    """Another organization has the alias or name (a concurrent creation, or an earlier one)."""


class IdentityProviderRefused(RuntimeError):
    """The identity provider refused the provisioning client, or answered what it never should: a deployment fault
    (the client, its secret or its roles), not one a retry fixes."""


class OrganizationDirectory(Protocol):
    """The identity provider's organizations, as tenant provisioning needs them."""

    async def find(self, alias: str) -> Organization | None:
        """The organization with exactly this alias."""
        ...

    async def create(self, alias: str, tenant_id: UUID) -> Organization:
        """Create it with alias and name `alias` and attribute `tenant_id`. Raises `OrganizationExists`."""
        ...

    async def delete(self, organization_id: str) -> None:
        """Delete it; one already gone is no error."""
        ...


def tenant_id_of(attributes: object) -> UUID | None:
    """The tenant id of an organization's attributes: exactly one value, a UUID in canonical form."""
    values = attributes.get("tenant_id") if isinstance(attributes, dict) else None
    if not isinstance(values, list) or len(values) != 1 or not isinstance(values[0], str):
        return None
    return UUID(values[0]) if _UUID.fullmatch(values[0]) else None


async def claim_organization(directory: OrganizationDirectory, slug: str) -> tuple[Organization, bool]:
    """The slug's organization, made with a new tenant id when there is none. `True` when this call made it.
    Raises `OrganizationConflict` when the slug's organization names no tenant id."""
    found = await directory.find(slug)
    created = False
    if found is None:
        try:
            found, created = await directory.create(slug, uuid7()), True
        except OrganizationExists:
            found = await directory.find(slug)  # made meanwhile by a concurrent creation
            if found is None:  # an organization holds the slug as its name, or as its alias under another name
                raise OrganizationConflict("another organization holds this slug as its name or alias") from None
    if found.tenant_id is None:
        raise OrganizationConflict("the slug's organization names no tenant id")
    if not found.enabled:
        raise OrganizationConflict("the slug's organization is disabled")
    return found, created
