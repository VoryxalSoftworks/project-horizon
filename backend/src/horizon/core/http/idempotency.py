"""`Idempotency-Key` for POST endpoints that create resources or start jobs (09-api-design §3.4).

A client that retries a create sends the same key. Within 24 hours the key answers with the first response:
same status, body and `Location`, plus `Idempotent-Replayed: true`. The same key with another request (another
method, path, body or user) is `422 idempotency_key_reused`. The header is optional; without it a POST runs
each time it is sent.

Keys live in PostgreSQL (`platform.idempotency_keys`, a tenant table), not in the cache, and the key is written
in the same transaction as what the request creates:
- Exactly once: the resource and its key commit together or not at all. A failed create leaves no key, so the
  client's retry runs it again.
- Concurrent duplicates: the second insert of a key waits on the first transaction's row (the primary key),
  then replays its response, or runs if the first rolled back. No request sees a half-done create.
- Durable: the cache evicts under memory pressure, and a key lost there would turn a retry into a duplicate.

Keys are per tenant. The request digest includes the user, so a user can never replay a response that was
made for another user of the same tenant. A stored response is at most `MAX_RESPONSE` bytes: creates answer
with the new resource's id and links, not with large documents. Expired keys (older than `TTL`) count as absent
and are taken over by the next request with that key; removing them is a scheduled job's work.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta

from fastapi import Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.responses import Response

from horizon.core.http.errors import IdempotencyKeyReused, IdempotentResponseTooLarge, InvalidIdempotencyKey
from horizon.core.http.identity import Identity, RequestIdentity

HEADER = "Idempotency-Key"
REPLAYED = "Idempotent-Replayed"
TTL = timedelta(hours=24)
MAX_RESPONSE = 64 * 1024  # bytes of body
_KEY = re.compile(r"[\x21-\x7e]{1,255}")  # visible ASCII, as the IETF draft's examples (UUIDs, random tokens)
_KEPT_HEADERS = ("content-type", "location")

_TAKE = text(
    """
    INSERT INTO platform.idempotency_keys (tenant_id, key, request_hash)
    VALUES (:tenant_id, :key, :request_hash)
    ON CONFLICT (tenant_id, key) DO UPDATE
        SET request_hash = EXCLUDED.request_hash, response_status = NULL, response_headers = NULL,
            response_body = NULL, created_at = now()
        WHERE idempotency_keys.created_at < now() - make_interval(secs => :ttl)
    RETURNING true
    """
)
_STORE = text(
    """
    UPDATE platform.idempotency_keys
    SET response_status = :status, response_headers = CAST(:headers AS jsonb), response_body = :body
    WHERE tenant_id = :tenant_id AND key = :key
    """
)
_STORED = text(
    """
    SELECT request_hash, response_status, response_headers, response_body FROM platform.idempotency_keys
    WHERE tenant_id = :tenant_id AND key = :key
    """
)


@dataclass(frozen=True, slots=True)
class IdempotentRequest:
    """A POST that may carry an `Idempotency-Key`. Run the create through `respond`, inside its transaction."""

    identity: RequestIdentity
    key: str | None
    request_hash: bytes

    async def respond(self, connection: AsyncConnection, create: Callable[[], Awaitable[Response]]) -> Response:
        """`create`'s response, or the stored one when this key already ran. `connection` is the tenant transaction
        `create` writes in, so the key commits with what it creates."""
        if self.key is None:
            return await create()
        ids = {"tenant_id": self.identity.tenant.tenant_id, "key": self.key}
        took = await connection.execute(_TAKE, {**ids, "request_hash": self.request_hash, "ttl": TTL.total_seconds()})
        if took.scalar() is None:
            return await self._replay(connection, ids)
        response = await create()
        body = bytes(response.body)
        if len(body) > MAX_RESPONSE:
            raise IdempotentResponseTooLarge(f"an idempotent response is at most {MAX_RESPONSE} bytes")
        headers = {name: response.headers[name] for name in _KEPT_HEADERS if name in response.headers}
        await connection.execute(
            _STORE, {**ids, "status": response.status_code, "headers": json.dumps(headers), "body": body}
        )
        return response

    async def _replay(self, connection: AsyncConnection, ids: dict[str, object]) -> Response:
        stored = (await connection.execute(_STORED, ids)).one()
        if bytes(stored.request_hash) != self.request_hash:
            raise IdempotencyKeyReused("this Idempotency-Key was used for another request")
        headers = {**stored.response_headers, REPLAYED: "true"}
        return Response(content=bytes(stored.response_body), status_code=stored.response_status, headers=headers)


async def idempotency(request: Request, identity: Identity) -> IdempotentRequest:
    """The request's `Idempotency-Key` and digest. Declaring this dependency marks a POST as idempotent."""
    key = request.headers.get(HEADER)
    if key is not None and _KEY.fullmatch(key) is None:
        raise InvalidIdempotencyKey("an Idempotency-Key is 1 to 255 visible ASCII characters")
    digest = hashlib.sha256()
    for part in (request.method, request.url.path, request.url.query, identity.user_id):
        digest.update(part.encode() + b"\x00")
    digest.update(await request.body())
    return IdempotentRequest(identity=identity, key=key, request_hash=digest.digest())


def not_idempotent(reason: str) -> Callable[[], Awaitable[None]]:
    """Marks a POST that takes no `Idempotency-Key`, with the reason (for example: it creates nothing)."""

    async def declared() -> None:
        return None

    declared.not_idempotent_reason = reason  # type: ignore[attr-defined]
    return declared
