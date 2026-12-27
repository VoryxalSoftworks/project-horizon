"""The sealed days' digests in the audit bucket: one JSON object per tenant and day, written once and locked in
compliance mode (08 §10; issue #213).

    audit/tenant=<id>/date=<YYYY-MM-DD>/digest.json

The object holds what the digest covers: the previous day's digest, the event count, each event's id and hash, and
the digest itself, so a check can name the event that changed. Ids and hashes only, never an event's content.

A day sealed before issue #498 has a second object beside it, `reseal.json`, locked for as long: the same day in the
new format, made while its addresses were still there (`domain.chain.reseal_day`).

On S3 and MinIO the bucket is versioned: a second locked write of a key adds a version, the first one is the
sealed day, and any other is reported by the check. On OCI the bucket is not versioned (OCI refuses retention rules
on a versioned bucket), and its retention rule refuses any overwrite.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from uuid import UUID

from horizon.core.platform.object_storage import ObjectAlreadyExists, ObjectNotFound, ObjectStorage
from horizon.modules.audit.domain.chain import DIGEST_SIZE, ChainEntry, DayChain, DigestFormat
from horizon.modules.audit.domain.schedule import RETENTION_YEARS


@dataclass(frozen=True, slots=True)
class StoredDigest:
    """A day's stored digest. `chain` is None when the object is not a digest of that tenant and day."""

    chain: DayChain | None
    versions: int  # more than one: the key was written again after the seal
    again: StoredDigest | None = None  # of a day in the first format: its second seal


class MalformedDigest(ValueError):
    """An object at a digest key that is not a digest of that tenant and day."""


def digest_key(tenant_id: UUID, day: date) -> str:
    return f"audit/tenant={tenant_id}/date={day.isoformat()}/digest.json"


def reseal_key(tenant_id: UUID, day: date) -> str:
    return f"audit/tenant={tenant_id}/date={day.isoformat()}/reseal.json"


def lock_until(day: date, lock_days: int | None, *, now: datetime) -> datetime:
    """Until when a day's digest is locked: as long as the log keeps the day's month, or `lock_days` from now."""
    if lock_days is not None:
        return now + timedelta(days=lock_days)
    month_after = date(day.year + day.month // 12, day.month % 12 + 1, 1)
    return datetime.combine(month_after.replace(year=month_after.year + RETENTION_YEARS), time(), UTC)


def encode(chain: DayChain) -> bytes:
    document = {
        "format": chain.format.value,
        "tenant": str(chain.tenant_id),
        "day": chain.day.isoformat(),
        "previous": chain.previous.hex(),
        "count": chain.count,
        "digest": chain.digest.hex(),
        "events": [[str(entry.event_id), entry.hash.hex()] for entry in chain.entries],
    }
    if chain.replaces is not None:
        document["replaces"] = chain.replaces.hex()
    return json.dumps(document, separators=(",", ":")).encode()


def decode(body: bytes, tenant_id: UUID, day: date) -> DayChain:
    """The digest of `tenant_id`'s `day`. Raises `MalformedDigest` for anything else."""
    try:
        document: dict[str, Any] = json.loads(body)
        form = DigestFormat(document["format"])  # another one: a ValueError
        entries = tuple(ChainEntry(UUID(event_id), _digest(value)) for event_id, value in document["events"])
        chain = DayChain(
            tenant_id=UUID(document["tenant"]),
            day=date.fromisoformat(document["day"]),
            previous=_digest(document["previous"]),
            entries=entries,
            digest=_digest(document["digest"]),
            format=form,
            replaces=_digest(document["replaces"]) if "replaces" in document else None,
        )
        count = document["count"]
    except (ValueError, KeyError, TypeError) as error:
        raise MalformedDigest("not a digest") from error
    if count != len(entries) or chain.tenant_id != tenant_id or chain.day != day:
        raise MalformedDigest("not the digest of this tenant and day")
    return chain


class DigestStore:
    def __init__(self, storage: ObjectStorage, *, lock_days: int | None, versioned: bool = True) -> None:
        self._storage = storage
        self._lock_days = lock_days
        self._versioned = versioned  # False on OCI, whose locked bucket keeps one object per key

    async def write(self, chain: DayChain) -> bool:
        """Store a sealed day once, or its second seal. False when it is already there, and is left as it is."""
        until = lock_until(chain.day, self._lock_days, now=datetime.now(UTC))
        try:
            await self._storage.put_locked(
                (digest_key if chain.replaces is None else reseal_key)(chain.tenant_id, chain.day),
                encode(chain),
                content_type="application/json",
                retain_until=until,
            )
        except ObjectAlreadyExists:
            return False
        return True

    async def read(self, tenant_id: UUID, day: date) -> StoredDigest | None:
        """The day's sealed digest, its first version, with its second seal if there is one. None without a digest."""
        stored = await self._read(digest_key(tenant_id, day), tenant_id, day)
        if stored is None or stored.chain is None or stored.chain.format is not DigestFormat.PLAIN:
            return stored
        return replace(stored, again=await self._read(reseal_key(tenant_id, day), tenant_id, day, again=True))

    async def _read(self, key: str, tenant_id: UUID, day: date, *, again: bool = False) -> StoredDigest | None:
        if self._versioned:
            versions = await self._storage.versions(key)
            if not versions:
                return None
            body, count = bytes(await self._storage.get_version(key, versions[0].version_id)), len(versions)
        else:
            try:
                body, count = bytes(await self._storage.get(key)), 1
            except ObjectNotFound:
                return None
        try:
            chain = decode(body, tenant_id, day)
        except MalformedDigest:
            return StoredDigest(None, count)
        # One in the place of the other is not what was sealed there.
        return StoredDigest(chain if (chain.replaces is not None) is again else None, count)

    async def first_day(self, tenant_id: UUID) -> date | None:
        """The tenant's earliest day with a digest: keys sort by date."""
        prefix = f"audit/tenant={tenant_id}/date="
        key = await self._storage.first_key(prefix)
        if key is None:
            return None
        try:
            return date.fromisoformat(key.removeprefix(prefix).split("/", 1)[0])
        except ValueError:
            return None


def _digest(value: str) -> bytes:
    raw = bytes.fromhex(value)
    if len(raw) != DIGEST_SIZE:
        raise ValueError("a digest is 32 bytes")
    return raw
