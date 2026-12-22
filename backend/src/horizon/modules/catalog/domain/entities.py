"""An item, location, customer or channel as the API reads it, and one version of its history."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID


@dataclass(frozen=True, slots=True)
class EntityRecord:
    id: UUID
    values: Mapping[str, object]  # the contract's columns, the code included; `attributes` as an object
    active: bool
    placeholder: bool
    valid_from: datetime  # when these values became valid

    @property
    def tag(self) -> str:
        """Names what the entity holds: equal content, equal tag, whoever wrote it."""
        content = [str(self.id), dict(self.values), self.active, self.placeholder]
        return hashlib.sha256(json.dumps(content, sort_keys=True, default=str).encode()).hexdigest()[:32]


@dataclass(frozen=True, slots=True)
class EntityVersion:
    record: EntityRecord
    valid_to: datetime | None  # when the next version replaced it; None for the current one
    batch_id: UUID | None  # the load that made it; None for a change through the API
