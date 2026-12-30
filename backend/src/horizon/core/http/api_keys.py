"""API keys: a tenant's own systems calling the API (ADR-0024, 08-multi-tenancy-and-security §2, §4.1).

The second credential of the request middleware, next to the access token. A key travels like one,
`Authorization: Bearer hzk_<tenant id>_<key id>_<secret>`, and its prefix tells them apart.

The tenant id in a key is a claim: it only chooses where the key's record is looked up, under RLS. The tenant context
counts once the SHA-256 of the secret matches the record, in constant time, and the key is neither expired nor
revoked. A key rewritten to name another tenant finds no record there. Every refusal is the same `401`; the reason
goes to the request's span (`auth.reason`), and neither the key nor its secret is ever logged.

A fast hash is enough because nobody chooses the secret: it is 256 random bits, which no one can guess offline. A slow
one (Argon2id) would let anyone exhaust the API with made-up keys.

An accepted key is remembered (by the SHA-256 of its text) for at most `REMEMBER`, never past its expiry, so a
revocation takes effect within that time in every process, whatever the wall clock does meanwhile. Refused keys are
not remembered: each costs one read by primary key. At most `LOOKUPS` reads run at once per process, so a flood of
made-up keys, which no rate limit counts, leaves the database's connections to everyone else.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import re
import secrets
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from opentelemetry import trace

from horizon.core.http.access_tokens import INVALID_TOKEN
from horizon.core.http.errors import Unauthenticated
from horizon.core.permissions import Permission
from horizon.core.tenancy import TenantContext

PREFIX = "hzk_"
REMEMBER = 30.0  # seconds an accepted key is remembered, so also how long a revoked one may still work
USE_SECONDS = 1.0  # what a request waits at most until the use of its key is recorded
REMEMBERED = 10_000  # accepted keys remembered per process
LOOKUPS = 4  # reads of key records at once per process; the others wait their turn
_SECRET_BYTES = 32
_KEY = re.compile(r"hzk_(?P<tenant>[0-9a-f]{32})_(?P<id>[0-9a-f]{32})_(?P<secret>[a-z2-7]{52})")

logger = logging.getLogger("horizon.api_keys")


@dataclass(frozen=True, slots=True)
class ApiKey:
    """A key as its holder has it. Its text is shown once, when it is made; only `secret_sha256` is stored."""

    tenant_id: UUID
    id: UUID
    secret: str

    @classmethod
    def new(cls, tenant_id: UUID, key_id: UUID) -> ApiKey:
        secret = base64.b32encode(secrets.token_bytes(_SECRET_BYTES)).decode().rstrip("=").lower()
        return cls(tenant_id, key_id, secret)

    @classmethod
    def parse(cls, text: str) -> ApiKey | None:
        """None for anything that is not a key's text."""
        found = _KEY.fullmatch(text)
        return None if found is None else cls(UUID(found["tenant"]), UUID(found["id"]), found["secret"])

    def __str__(self) -> str:
        return f"{PREFIX}{self.tenant_id.hex}_{self.id.hex}_{self.secret}"

    def __repr__(self) -> str:
        return f"ApiKey(id={self.id!r}, secret=...)"  # never print the secret

    @property
    def secret_sha256(self) -> bytes:
        return hashlib.sha256(self.secret.encode()).digest()


@dataclass(frozen=True, slots=True)
class KeyRecord:
    """What is stored of a key, as far as accepting it goes."""

    secret_sha256: bytes
    permissions: frozenset[Permission]
    expires_at: datetime
    revoked: bool


@dataclass(frozen=True, slots=True)
class KeyCaller:
    """What an accepted key says about its bearer."""

    tenant: TenantContext
    key_id: UUID
    permissions: frozenset[Permission]


# The record of a key of the context's tenant, or None. Reads under RLS.
FindKey = Callable[[TenantContext, UUID], Awaitable[KeyRecord | None]]
# Told of a key that was accepted by its record, so at most once in `REMEMBER` per process.
KeyUsed = Callable[[KeyCaller], Awaitable[None]]


def bearer_key(authorization: str | None) -> str | None:
    """The text of the API key in an `Authorization` header, or None when it carries something else."""
    scheme, _, credential = (authorization or "").partition(" ")
    credential = credential.strip()
    return credential if scheme.lower() == "bearer" and credential.startswith(PREFIX) else None


class _Rejected(Exception):
    """A key that is not accepted; `reason` is for the span only."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ApiKeyVerifier:
    def __init__(
        self,
        find: FindKey,
        *,
        used: KeyUsed | None = None,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._find = find
        self._used = used
        self._clock = clock
        self._monotonic = monotonic
        self._lookups = asyncio.Semaphore(LOOKUPS)
        # digest → caller, the key's expiry (epoch), remembered until (monotonic)
        self._remembered: OrderedDict[bytes, tuple[KeyCaller, float, float]] = OrderedDict()

    async def verify(self, text: str) -> KeyCaller:
        """The caller a key acts for. Raises `Unauthenticated` for any key that is not accepted."""
        span = trace.get_current_span()
        try:
            caller = await self._verify(text)
        except _Rejected as rejected:
            span.set_attribute("auth.outcome", "rejected")
            span.set_attribute("auth.reason", rejected.reason)
            raise Unauthenticated("a valid access token is required", challenge=INVALID_TOKEN) from None
        span.set_attribute("auth.outcome", "accepted")
        return caller

    async def _verify(self, text: str) -> KeyCaller:
        digest = hashlib.sha256(text.encode()).digest()
        caller = self._recall(digest)
        if caller is not None:
            return caller
        async with self._lookups:
            asked = self._monotonic()  # before the read, so a revocation during it is not outlived
            caller, expires = await self._check(text)
        first = digest not in self._remembered  # of the requests that came together
        self._remembered[digest] = (caller, expires, asked + REMEMBER)
        if len(self._remembered) > REMEMBERED:
            self._remembered.popitem(last=False)
        if first:
            await self._tell_used(caller)
        return caller

    async def _tell_used(self, caller: KeyCaller) -> None:
        """The key passed every check: that its use cannot be recorded never refuses a request."""
        if self._used is None:
            return
        try:
            async with asyncio.timeout(USE_SECONDS):
                await self._used(caller)
        except Exception as error:  # noqa: BLE001 - whatever it is, the caller is who the key says
            extra = {"tenant_id": str(caller.tenant.tenant_id), "key_id": str(caller.key_id)}
            logger.warning("the use of an API key was not recorded", extra={**extra, "error": type(error).__name__})

    def _recall(self, digest: bytes) -> KeyCaller | None:
        remembered = self._remembered.get(digest)
        if remembered is None:
            return None
        caller, expires, until = remembered
        if self._clock() >= expires or self._monotonic() >= until:
            del self._remembered[digest]
            return None
        self._remembered.move_to_end(digest)
        return caller

    async def _check(self, text: str) -> tuple[KeyCaller, float]:
        """The caller and the key's expiry."""
        key = ApiKey.parse(text)
        if key is None:
            raise _Rejected("key_malformed")
        claimed = TenantContext(key.tenant_id)  # to look the key up, under RLS: not proof of anything by itself
        record = await self._find(claimed, key.id)
        if record is None:
            raise _Rejected("key_unknown")
        if not hmac.compare_digest(record.secret_sha256, key.secret_sha256):
            raise _Rejected("key_secret")
        if record.revoked:
            raise _Rejected("key_revoked")
        expires = record.expires_at.timestamp()
        if self._clock() >= expires:
            raise _Rejected("key_expired")
        return KeyCaller(claimed, key.id, record.permissions), expires
