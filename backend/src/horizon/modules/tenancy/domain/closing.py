"""Closing a tenant: its access ends, and its data waits before anything may erase it (ADR-0026)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from horizon.modules.tenancy.domain.errors import InvalidReference

# The same rule is a CHECK constraint on tenancy.closings; this one gives the caller a typed error first.
REFERENCE_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/#-]{0,99}")


@dataclass(frozen=True, slots=True)
class Closing:
    """One closing of a tenant. The database writes its times: the earliest erasure is 14 days after the closing."""

    id: UUID
    reference: str  # the id of the customer's written request, never a person's name
    closed_at: datetime
    erase_after: datetime
    reopened_at: datetime | None


def valid_reference(reference: str) -> str:
    if not REFERENCE_PATTERN.fullmatch(reference):
        raise InvalidReference("a reference is 1 to 100 letters, digits and . _ / # -, starting with a letter or digit")
    return reference
