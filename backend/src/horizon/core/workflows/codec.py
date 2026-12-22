"""The payload codec: every workflow and activity payload is encrypted with its tenant's data key, so Temporal
(Temporal Cloud included) stores only ciphertext (ADR-0006, 08 §4.2 and §6).

Envelope encryption: a data key, made and wrapped by the key service under the tenant's key
(`HORIZON_TENANT_KEY_PATTERN`, one key reference per tenant), encrypts the serialized payload with AES-256-GCM.
The ciphertext carries the tenant id and the wrapped data key; the tenant id and the wrapped key are also the
authenticated data, so neither can be swapped.

The SDK gives the codec the workflow id of every payload it encodes or decodes (a serialization context), and
the id names the tenant (`t-<tenant>:<kind>:<key>`, conventions.py). So:
- A payload is encrypted for the tenant its workflow id names; with no tenant in the context, nothing is
  encoded: plaintext never leaves the process.
- A payload is decrypted only for the tenant of its workflow: a payload of tenant A in a workflow of tenant B
  is refused before any key is asked for, and its data key unwraps only under A's key anyway (the key service
  binds a wrapped key to its reference). With no tenant in the context, nothing is decoded either.
- A plain payload is refused: Temporal never hands a worker unencrypted input.
- Failure messages and stack traces travel inside an encoded failure (horizon.core.temporal).

Within one tenant, a payload is not bound to its workflow: a payload copied from one of the tenant's workflows
into another decrypts there. Payloads cross no tenant this way, and what an activity may act on is bound to
its workflow by the grant (horizon.core.grants).

Cost: each process keeps one data key per tenant for encrypting, renewed after `DATA_KEY_TTL` or
`MAX_MESSAGES`, and the data keys it has unwrapped for decrypting, for `DATA_KEY_TTL` so that a disabled or
deleted tenant key (crypto-shredding) takes effect. Both are bounded LRUs, and concurrent misses share one key
service call. A workflow costs about one key service call per process per tenant-hour, not one per payload.

Operators read history as ciphertext: there is no codec server (08 §4.2).
"""

from __future__ import annotations

import asyncio
import os
import re
import time
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Self

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from temporalio.api.common.v1 import Payload
from temporalio.converter import PayloadCodec, SerializationContext, WithSerializationContext

from horizon.core.platform.key_service import KeyService

ENCODING = b"binary/horizon-tenant-aead"
TENANT = "horizon-tenant"
DATA_KEY = "horizon-data-key"
DATA_KEY_TTL = timedelta(hours=1)
MAX_MESSAGES = 2**32  # random 96-bit nonces: at most 2^32 messages under one key (NIST SP 800-38D)
CACHE_SIZE = 10_000  # tenants, per cache
_VERSION = b"\x01"
_NONCE_BYTES = 12
_TENANT_ID = re.compile(r"t-([0-9a-f-]{36}):")


class PayloadRejected(Exception):
    """A payload that is not a valid ciphertext of the expected tenant. The message never holds a value."""


def tenant_of(workflow_id: str | None) -> str | None:
    """The tenant a workflow id names, or None for an id that names no tenant."""
    found = _TENANT_ID.match(workflow_id or "")
    if found is None:
        return None
    try:
        canonical = str(uuid.UUID(found[1]))
    except ValueError:
        return None
    return canonical if canonical == found[1] else None


@dataclass(slots=True)
class _Sealing:
    aead: AESGCM
    wrapped: bytes
    made_at: float
    used: int = 0


class _Cache[Key, Value]:
    """A bounded LRU whose entries live `ttl` seconds, with single flight for misses."""

    def __init__(self, size: int, ttl: float, clock: Callable[[], float]) -> None:
        self._size = size
        self._ttl = ttl
        self._clock = clock
        self._entries: OrderedDict[Key, tuple[float, Value]] = OrderedDict()
        self._loading: dict[Key, asyncio.Future[Value]] = {}

    def fresh(self, key: Key) -> Value | None:
        entry = self._entries.get(key)
        if entry is None or self._clock() - entry[0] >= self._ttl:
            return None
        self._entries.move_to_end(key)
        return entry[1]

    def drop(self, key: Key) -> None:
        self._entries.pop(key, None)

    async def get(self, key: Key, load: Callable[[], Awaitable[Value]]) -> Value:
        found = self.fresh(key)
        if found is not None:
            return found
        loading = self._loading.get(key)
        if loading is None:
            loading = asyncio.ensure_future(load())
            self._loading[key] = loading
            loading.add_done_callback(lambda done: self._settle(key, done))
        return await asyncio.shield(loading)  # a cancelled caller never cancels the others' call

    def _settle(self, key: Key, done: asyncio.Future[Value]) -> None:
        del self._loading[key]
        if done.cancelled() or done.exception() is not None:
            return  # failures are never remembered
        self._entries[key] = (self._clock(), done.result())
        self._entries.move_to_end(key)
        if len(self._entries) > self._size:
            self._entries.popitem(last=False)


class TenantKeys:
    """Each tenant's data keys in this process, shared by every copy of the codec."""

    def __init__(
        self,
        keys: KeyService,
        pattern: str,
        *,
        clock: Callable[[], float] = time.monotonic,
        cache_size: int = CACHE_SIZE,
    ) -> None:
        if pattern.count("{tenant_id}") != 1 or pattern.replace("{tenant_id}", "").count("{"):
            raise ValueError("the tenant key pattern names {tenant_id} once and nothing else")
        self._keys = keys
        self._pattern = pattern
        self._clock = clock
        ttl = DATA_KEY_TTL.total_seconds()
        self._sealing: _Cache[str, _Sealing] = _Cache(cache_size, ttl, clock)
        self._opening: _Cache[tuple[str, bytes], AESGCM] = _Cache(cache_size, ttl, clock)

    def key_ref(self, tenant: str) -> str:
        return self._pattern.replace("{tenant_id}", tenant)

    async def sealing(self, tenant: str, count: int) -> _Sealing:
        """The data key that encrypts `tenant`'s next `count` payloads."""
        sealing = await self._sealing.get(tenant, lambda: self._new(tenant))
        if sealing.used + count > MAX_MESSAGES:
            self._sealing.drop(tenant)
            sealing = await self._sealing.get(tenant, lambda: self._new(tenant))
        sealing.used += count
        return sealing

    async def opening(self, tenant: str, wrapped: bytes) -> AESGCM:
        """The data key `wrapped` under `tenant`'s key, for decrypting. Raises `KeyServiceError` when it does
        not unwrap there."""

        async def unwrap() -> AESGCM:
            return AESGCM(await self._keys.decrypt_data_key(self.key_ref(tenant), wrapped))

        return await self._opening.get((tenant, wrapped), unwrap)

    async def _new(self, tenant: str) -> _Sealing:
        made = await self._keys.generate_data_key(self.key_ref(tenant))
        return _Sealing(AESGCM(made.plaintext), made.wrapped, self._clock())


def _aad(tenant: str, wrapped: bytes) -> bytes:
    return _VERSION + tenant.encode() + b"\0" + wrapped


class TenantPayloadCodec(PayloadCodec, WithSerializationContext):
    """Encrypts payloads for the tenant of their workflow. Install it on every client (horizon.core.temporal)."""

    def __init__(self, keys: TenantKeys, tenant: str | None = None) -> None:
        self._keys = keys
        self._tenant = tenant

    def with_context(self, context: SerializationContext) -> Self:
        workflow_id = getattr(context, "workflow_id", None)
        return type(self)(self._keys, tenant_of(workflow_id if isinstance(workflow_id, str) else None))

    async def encode(self, payloads: Sequence[Payload]) -> list[Payload]:
        if self._tenant is None:
            raise PayloadRejected("a payload outside a tenant workflow is never sent")
        tenant = self._tenant
        sealing = await self._keys.sealing(tenant, len(payloads))
        sealed = []
        for payload in payloads:
            nonce = os.urandom(_NONCE_BYTES)
            data = sealing.aead.encrypt(nonce, payload.SerializeToString(), _aad(tenant, sealing.wrapped))
            sealed.append(
                Payload(
                    metadata={"encoding": ENCODING, TENANT: tenant.encode(), DATA_KEY: sealing.wrapped},
                    data=_VERSION + nonce + data,
                )
            )
        return sealed

    async def decode(self, payloads: Sequence[Payload]) -> list[Payload]:
        return [await self._open(payload) for payload in payloads]

    async def _open(self, payload: Payload) -> Payload:
        if self._tenant is None:
            raise PayloadRejected("a payload outside a tenant workflow is never read")
        if payload.metadata.get("encoding") != ENCODING:
            raise PayloadRejected("the payload is not encrypted")
        try:
            tenant = payload.metadata[TENANT].decode()
        except (KeyError, UnicodeDecodeError):
            raise PayloadRejected("the payload names no tenant") from None
        if tenant_of(f"t-{tenant}:") != tenant:
            raise PayloadRejected("the payload names no tenant")
        if tenant != self._tenant:
            raise PayloadRejected("the payload is another tenant's")
        wrapped = payload.metadata.get(DATA_KEY, b"")
        data = payload.data
        if not wrapped or len(data) < 1 + _NONCE_BYTES or data[:1] != _VERSION:
            raise PayloadRejected("the payload is not a ciphertext")
        aead = await self._keys.opening(tenant, wrapped)
        try:
            plaintext = aead.decrypt(data[1 : 1 + _NONCE_BYTES], data[1 + _NONCE_BYTES :], _aad(tenant, wrapped))
        except InvalidTag:
            raise PayloadRejected("the payload does not decrypt") from None
        return Payload.FromString(plaintext)
