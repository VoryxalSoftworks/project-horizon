"""The hash chain of a tenant's audit day (08 §10; issue #213).

An event's hash covers every column of its row, in a versioned encoding. A day's chain starts at the previous
day's digest (or the tenant's genesis value), adds each event in key order (`occurred_at`, `id`), and its last
value is the day's digest. The chain is computed when the day is sealed, never when an event is written, so a
write waits for no other transaction.

Changing the encoding changes every digest: add a new `FORMAT_VERSION` and keep verifying old days with the old
one.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from uuid import UUID

from horizon.modules.audit.domain.event import Event

FORMAT_VERSION = 1
DIGEST_SIZE = 32
_EVENT_TAG = b"horizon-audit-event-v1"
_GENESIS_TAG = b"horizon-audit-v1"
_NULL = b"\xff\xff\xff\xff"


@dataclass(frozen=True, slots=True)
class ChainEntry:
    event_id: UUID
    hash: bytes


@dataclass(frozen=True, slots=True)
class DayChain:
    """A sealed day: what its digest covers and the digest itself."""

    tenant_id: UUID
    day: date
    previous: bytes
    entries: tuple[ChainEntry, ...]
    digest: bytes

    @property
    def count(self) -> int:
        return len(self.entries)


def genesis(tenant_id: UUID) -> bytes:
    """Where a tenant's first day starts."""
    return hashlib.sha256(_GENESIS_TAG + tenant_id.bytes).digest()


def event_hash(tenant_id: UUID, event: Event) -> bytes:
    fields: tuple[str | None, ...] = (
        str(tenant_id),
        str(event.id),
        _instant(event.occurred_at),
        event.actor_type.value,
        event.actor_id,
        event.action,
        event.target_type,
        event.target_id,
        json.dumps(dict(event.details), sort_keys=True, separators=(",", ":"), ensure_ascii=False),
        event.request_id,
        event.trace_id,
        event.ip,
        event.user_agent,
    )
    digest = hashlib.sha256(_EVENT_TAG)
    for value in fields:
        digest.update(_field(value))
    return digest.digest()


def link(previous: bytes, entry_hash: bytes) -> bytes:
    return hashlib.sha256(previous + entry_hash).digest()


def seal_day(tenant_id: UUID, day: date, previous: bytes, events: Iterable[Event]) -> DayChain:
    """Chain a day's events, in key order, from the previous day's digest."""
    if len(previous) != DIGEST_SIZE:
        raise ValueError("a digest is 32 bytes")
    ordered = sorted(events, key=lambda event: (event.occurred_at, event.id.int))
    current = previous
    entries: list[ChainEntry] = []
    for event in ordered:
        if event.occurred_at.astimezone(UTC).date() != day:
            raise ValueError(f"event {event.id} is not of {day.isoformat()}")
        entry = ChainEntry(event.id, event_hash(tenant_id, event))
        current = link(current, entry.hash)
        entries.append(entry)
    return DayChain(tenant_id, day, previous, tuple(entries), current)


def _instant(moment: datetime) -> str:
    if moment.tzinfo is None:
        raise ValueError("an event's time has a time zone")
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _field(value: str | None) -> bytes:
    if value is None:
        return _NULL
    encoded = value.encode()
    return len(encoded).to_bytes(4, "big") + encoded
