"""The sealed days' digests in the audit bucket: one JSON object per tenant and day, written once and locked in
compliance mode (08 §10; issue #213).

    audit/tenant=<id>/date=<YYYY-MM-DD>/digest.json

The object holds what the digest covers: the previous day's digest, the event count, each event's id and hash, and
the digest itself, so a check can name the event that changed. Ids and hashes only, never an event's content.

The bucket is versioned. A second write of a key with the audit worker's credentials adds a version: the first one
is the sealed day, and any other is reported by the check.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from uuid import UUID

from horizon.core.platform.object_storage import ObjectAlreadyExists, ObjectStorage
from horizon.modules.audit.domain.chain import DIGEST_SIZE, FORMAT_VERSION, ChainEntry, DayChain

RETENTION_YEARS = 5  # the audit log's (02-data-platform §6), which drops whole months


@dataclass(frozen=True, slots=True)
class StoredDigest:
    chain: DayChain
    versions: int  # more than one: the key was written again after the seal


def digest_key(tenant_id: UUID, day: date) -> str:
    return f"audit/tenant={tenant_id}/date={day.isoformat()}/digest.json"


def lock_until(day: date, lock_days: int | None, *, now: datetime) -> datetime:
    """Until when a day's digest is locked: as long as the log keeps the day's month, or `lock_days` from now."""
    if lock_days is not None:
        return now + timedelta(days=lock_days)
    month_after = date(day.year + day.month // 12, day.month % 12 + 1, 1)
    return datetime.combine(month_after.replace(year=month_after.year + RETENTION_YEARS), time(), UTC)


def encode(chain: DayChain) -> bytes:
    document = {
        "format": FORMAT_VERSION,
        "tenant": str(chain.tenant_id),
        "day": chain.day.isoformat(),
        "previous": chain.previous.hex(),
        "count": chain.count,
        "digest": chain.digest.hex(),
        "events": [[str(entry.event_id), entry.hash.hex()] for entry in chain.entries],
    }
    return json.dumps(document, separators=(",", ":")).encode()


def decode(body: bytes) -> DayChain:
    document: dict[str, Any] = json.loads(body)
    if document.get("format") != FORMAT_VERSION:
        raise ValueError(f"unknown digest format {document.get('format')!r}")
    entries = tuple(ChainEntry(UUID(event_id), _digest(value)) for event_id, value in document["events"])
    if document["count"] != len(entries):
        raise ValueError("the digest's count does not match its events")
    return DayChain(
        tenant_id=UUID(document["tenant"]),
        day=date.fromisoformat(document["day"]),
        previous=_digest(document["previous"]),
        entries=entries,
        digest=_digest(document["digest"]),
    )


class DigestStore:
    def __init__(self, storage: ObjectStorage, *, lock_days: int | None) -> None:
        self._storage = storage
        self._lock_days = lock_days

    async def write(self, chain: DayChain) -> bool:
        """Store a sealed day once. False when the day already has a digest, which is left as it is."""
        until = lock_until(chain.day, self._lock_days, now=datetime.now(UTC))
        try:
            await self._storage.put_locked(
                digest_key(chain.tenant_id, chain.day),
                encode(chain),
                content_type="application/json",
                retain_until=until,
            )
        except ObjectAlreadyExists:
            return False
        return True

    async def read(self, tenant_id: UUID, day: date) -> StoredDigest | None:
        """The day's sealed digest, its first version, or None when the day has none."""
        key = digest_key(tenant_id, day)
        versions = await self._storage.versions(key)
        if not versions:
            return None
        return StoredDigest(decode(await self._storage.get_version(key, versions[0].version_id)), len(versions))


def _digest(value: str) -> bytes:
    raw = bytes.fromhex(value)
    if len(raw) != DIGEST_SIZE:
        raise ValueError("a digest is 32 bytes")
    return raw
