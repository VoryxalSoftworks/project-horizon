"""Erasing a closed tenant (ADR-0028)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from horizon.modules.tenancy.domain.closing import Closing
from horizon.modules.tenancy.domain.tenant import Tenant

# What a store holds: numbers, by table, prefix or kind.
type Held = Mapping[str, int | Mapping[str, int]]


@dataclass(frozen=True, slots=True)
class Erasure:
    """The record of a tenant's erasure. The database writes its times."""

    closing_id: UUID
    begun_at: datetime
    held: Mapping[str, Held]  # by store, when it began
    found_at: datetime  # when something was last found and erased
    erased_at: datetime | None  # since when a look at every store finds nothing
    certified_at: datetime | None = None
    certificate_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class ErasurePreview:
    """What an erasure would do. It changed nothing."""

    tenant: Tenant
    closing: Closing | None
    erasure: Erasure | None  # one that began before
    held: Mapping[str, Held]  # by store; a store that could not be asked is missing, and in `refusals`
    refusals: tuple[str, ...]  # why it may not begin now


@dataclass(frozen=True, slots=True)
class Erased:
    erasure: Erasure
    now: Mapping[str, int]  # what this command found and erased, by store; empty when nothing was left


def something(held: Held) -> bool:
    return any(something(each) if isinstance(each, Mapping) else each for each in held.values())
