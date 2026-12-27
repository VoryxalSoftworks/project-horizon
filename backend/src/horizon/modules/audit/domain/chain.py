"""The hash chain of a tenant's audit day (08 §10; issue #213).

An event's hash covers every column of its row, in a versioned encoding. A day's chain starts at the previous
day's digest (or the tenant's genesis value), adds each event in key order (`occurred_at`, `id`), and its last
value is the day's digest. The chain is computed when the day is sealed, never when an event is written, so a
write waits for no other transaction.

Two formats (issue #498):

- `DigestFormat.PLAIN`, until then: the hash covers the address and the browser themselves. Nobody can compute it once
  they are gone, and an address could be guessed from it.
- `DigestFormat.PROOF`, since: it covers their proof (`domain.address`), which stays. A day sealed in the first format
  is sealed once more in this one (`reseal_day`): that chain also covers the first digest, so it stands on it, and goes
  on into the days sealed since.

Changing an encoding changes every digest: add a format, and keep verifying old days with theirs.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from enum import IntEnum
from uuid import UUID

from horizon.modules.audit.domain.address import covered_proof, proof_holds
from horizon.modules.audit.domain.encoding import field
from horizon.modules.audit.domain.event import Event, HashFormat

DIGEST_SIZE = 32
_GENESIS_TAG = b"horizon-audit-v1"


class DigestFormat(IntEnum):
    PLAIN = 1
    PROOF = 2


_EVENT_TAGS = {DigestFormat.PLAIN: b"horizon-audit-event-v1", DigestFormat.PROOF: b"horizon-audit-event-v2"}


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
    format: DigestFormat = DigestFormat.PROOF
    replaces: bytes | None = None  # of a day sealed again: its first digest, which this chain covers

    @property
    def count(self) -> int:
        return len(self.entries)


def genesis(tenant_id: UUID) -> bytes:
    """Where a tenant's first day starts."""
    return hashlib.sha256(_GENESIS_TAG + tenant_id.bytes).digest()


def event_hash(tenant_id: UUID, event: Event, form: DigestFormat = DigestFormat.PROOF) -> bytes:
    fields: tuple[str | bytes | None, ...] = (
        str(tenant_id),
        str(event.id),
        _instant(event.occurred_at),
        event.actor_type.value,
        event.actor_id,
        event.action,
        event.target_type,
        event.target_id,
        json.dumps(dict(event.details), sort_keys=True, separators=(",", ":"), ensure_ascii=False),
    )
    if form is DigestFormat.PLAIN:
        fields += (event.request_id, event.trace_id, event.ip, event.user_agent)
    else:
        proof = covered_proof(event)
        # The proof of an old event covers its request and trace ids, which go with its address.
        in_proof = event.hash_format is HashFormat.PLAIN and proof is not None
        ids = (None, None) if in_proof else (event.request_id, event.trace_id)
        fields += (str(event.hash_format.value), *ids, proof)
    return hashlib.sha256(_EVENT_TAGS[form] + b"".join(field(value) for value in fields)).digest()


def link(previous: bytes, entry_hash: bytes) -> bytes:
    return hashlib.sha256(previous + entry_hash).digest()


def seal_day(
    tenant_id: UUID, day: date, previous: bytes, events: Iterable[Event], form: DigestFormat = DigestFormat.PROOF
) -> DayChain:
    """Chain a day's events, in key order, from the previous day's digest."""
    entries = _entries(tenant_id, day, events, form)
    return DayChain(tenant_id, day, previous, entries, chain_digest(previous, entries), form)


def reseal_day(first: DayChain, previous: bytes, events: Iterable[Event]) -> DayChain:
    """Chain a day sealed in the first format again, from the previous day's digest in the new one. Only the events that
    are still as they were sealed, and that will be provable once their address is gone, are in it."""
    sealed = {entry.event_id: entry.hash for entry in first.entries}
    same = [
        event
        for event in events
        if event.hash_format is HashFormat.PLAIN
        and proof_holds(event)
        and sealed.get(event.id) == event_hash(first.tenant_id, event, DigestFormat.PLAIN)
    ]
    entries = _entries(first.tenant_id, first.day, same, DigestFormat.PROOF)
    digest = chain_digest(previous, entries, first.digest)
    return DayChain(first.tenant_id, first.day, previous, entries, digest, DigestFormat.PROOF, first.digest)


def chain_digest(previous: bytes, entries: Iterable[ChainEntry], replaces: bytes | None = None) -> bytes:
    if len(previous) != DIGEST_SIZE:
        raise ValueError("a digest is 32 bytes")
    current = previous if replaces is None else link(previous, replaces)
    for entry in entries:
        current = link(current, entry.hash)
    return current


def _entries(tenant_id: UUID, day: date, events: Iterable[Event], form: DigestFormat) -> tuple[ChainEntry, ...]:
    ordered = sorted(events, key=lambda event: (event.occurred_at, event.id.int))
    for event in ordered:
        if event.occurred_at.astimezone(UTC).date() != day:
            raise ValueError(f"event {event.id} is not of {day.isoformat()}")
    return tuple(ChainEntry(event.id, event_hash(tenant_id, event, form)) for event in ordered)


def _instant(moment: datetime) -> str:
    if moment.tzinfo is None:
        raise ValueError("an event's time has a time zone")
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
