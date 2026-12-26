"""The certificates of erasure, locked in the audit bucket (ADR-0028):

    audit/tenant=<id>/certificate-<when nothing was left>.json

The date is in the key because a locked object cannot be replaced: when something is found after a certificate was
written and before the database kept its hash, the next one has a key of its own.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID

from horizon.core.platform.object_storage import ObjectAlreadyExists, ObjectStorage

LOCKED_FOR = timedelta(days=5 * 365 + 2)


class Certificates:
    def __init__(self, storage: ObjectStorage, *, locked_for: timedelta = LOCKED_FOR) -> None:
        self._storage = storage
        self._locked_for = locked_for

    async def keep(self, tenant_id: UUID, erased_at: datetime, body: bytes) -> bytes:
        """Lock the document, and return what is locked: one that an earlier try wrote stays as it is."""
        key = _key(tenant_id, erased_at)
        until = datetime.now(UTC) + self._locked_for
        try:
            await self._storage.put_locked(key, body, content_type="application/json", retain_until=until)
        except ObjectAlreadyExists:
            return await self.read(tenant_id, erased_at)
        return body

    async def read(self, tenant_id: UUID, erased_at: datetime) -> bytes:
        return bytes(await self._storage.get(_key(tenant_id, erased_at)))


def _key(tenant_id: UUID, erased_at: datetime) -> str:
    return f"audit/tenant={tenant_id}/certificate-{erased_at.astimezone(UTC):%Y%m%dT%H%M%S.%fZ}.json"
