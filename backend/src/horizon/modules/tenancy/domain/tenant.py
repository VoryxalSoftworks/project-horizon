"""The tenant: one customer company (08-multi-tenancy-and-security §1)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from horizon.modules.tenancy.domain.errors import InvalidSlug, InvalidTenantName

TenantStatus = Literal["active", "suspended", "closing", "erasing", "erased"]

# The same rule is a CHECK constraint on tenancy.tenants; this one gives the caller a typed error first.
SLUG_PATTERN = re.compile(r"[a-z][a-z0-9-]{2,39}")
NAME_MAX_LENGTH = 200


@dataclass(frozen=True, slots=True)
class Tenant:
    id: UUID
    slug: str
    name: str
    status: TenantStatus
    created_at: datetime


def valid_slug(slug: str) -> str:
    if not SLUG_PATTERN.fullmatch(slug):
        raise InvalidSlug("a slug is 3 to 40 lowercase letters, digits or hyphens, starting with a letter")
    return slug


def valid_name(name: str) -> str:
    name = name.strip()
    if not 1 <= len(name) <= NAME_MAX_LENGTH:
        raise InvalidTenantName(f"a tenant name has 1 to {NAME_MAX_LENGTH} characters")
    return name
