"""The certificates of erasure, locked in the audit bucket (ADR-0028):

    audit/tenant=<id>/certificate-<SHA-256>.json

The hash in the key is the one that the database and the audit log keep. A locked object cannot be replaced, so a
command that stopped before the database kept the hash leaves a document that counts for nothing, and the next one
writes its own, with what is true by then.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID

from horizon.core.platform.object_storage import ObjectStorage

LOCKED_FOR = timedelta(days=5 * 365 + 2)


class Certificates:
    def __init__(self, storage: ObjectStorage, *, locked_for: timedelta = LOCKED_FOR) -> None:
        self._storage = storage
        self._locked_for = locked_for

    async def keep(self, tenant_id: UUID, sha256: str, body: bytes) -> None:
        until = datetime.now(UTC) + self._locked_for
        key = _key(tenant_id, sha256)
        await self._storage.put_locked(key, body, content_type="application/json", retain_until=until)

    async def read(self, tenant_id: UUID, sha256: str) -> bytes:
        return bytes(await self._storage.get(_key(tenant_id, sha256)))


def _key(tenant_id: UUID, sha256: str) -> str:
    return f"audit/tenant={tenant_id}/certificate-{sha256}.json"
