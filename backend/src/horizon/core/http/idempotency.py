"""`Idempotency-Key` for POST endpoints that create resources or start jobs (09-api-design §3.4).

A client that retries a create sends the same key. Within 24 hours the key answers with the first response:
same status, body and `Location`, plus `Idempotent-Replayed: true`. The same key with another request (another
method, path, body or user) is `422 idempotency_key_reused`. The header is optional; without it a POST runs
each time it is sent.

Keys live in PostgreSQL (`platform.idempotency_keys`, a tenant table), not in the cache, and the key is written
in the same transaction as what the request creates:
- Exactly once: the resource and its key commit together or not at all. A failed create leaves no key, so the
  client's retry runs it again. That covers database writes only: a create that starts a job starts its
  workflow with `workflow_key` as the workflow's key, so a create that runs again after a rollback finds the
  job already started (start_tenant_workflow refuses a second start of an id) instead of starting another.
- Concurrent duplicates: the second insert of a key waits on the first transaction's row (the primary key) for at
  most `LOCK_WAIT`, then replays the first response, or runs if the first rolled back. A create still running
  after that answers `409 idempotency_key_in_use`, and the client retries later: a slow create never holds a
  connection per retry. `respond` is the first statement of the create's transaction, so that wait is the
  only lock the duplicate waits for.
- Durable: the cache evicts under memory pressure, and a key lost there would turn a retry into a duplicate.

Only answers below 500 are stored. A create that answers with a 5xx itself keeps no response: its key is
marked expired, so the retry runs again.

Keys are per tenant. The request digest includes the user, so a user can never replay a response that was
made for another user of the same tenant. A stored response is at most `MAX_RESPONSE` bytes: creates answer
with the new resource's id and links, not with large documents. Expired keys (older than `TTL`) count as absent
and are taken over by the next request with that key. A daily purge removes them
(`horizon.core.workflows.idempotency_purge`). A key that is taken writes its tenant's purge row in
`core.due_work` too, once, in the same transaction.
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
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.responses import Response

from horizon.core.http.errors import (
    IdempotencyKeyInUse,
    IdempotencyKeyReused,
    IdempotentResponseTooLarge,
    InvalidIdempotencyKey,
    raises,
)
from horizon.core.http.identity import Identity, RequestIdentity

HEADER = "Idempotency-Key"
REPLAYED = "Idempotent-Replayed"
TTL = timedelta(hours=24)
LOCK_WAIT = timedelta(seconds=2)  # how long a duplicate waits for the first request's transaction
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
_RELEASE = text(
    """
    UPDATE platform.idempotency_keys SET created_at = '-infinity'
    WHERE tenant_id = :tenant_id AND key = :key
    """
)
# The tenant's daily purge (ADR-0020): due a day after its first key; a row already there is left as it is.
PURGE_KIND = "idempotency-purge"
PURGE_ITEM = "keys"
# Read first, so the common case, a row already there, writes nothing.
_PURGE_DUE = text(
    """
    INSERT INTO core.due_work (tenant_id, kind, item_id, due_at)
    SELECT :tenant_id, :kind, :item, now() + make_interval(secs => :ttl)
    WHERE NOT EXISTS (
        SELECT 1 FROM core.due_work WHERE tenant_id = :tenant_id AND kind = :kind AND item_id = :item
    )
    ON CONFLICT (tenant_id, kind, item_id) DO NOTHING
    """
)
_LOCK_WAIT = text("SELECT set_config('lock_timeout', :wait, true)")
_LOCK_NOT_AVAILABLE = "55P03"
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

    @property
    def workflow_key(self) -> str | None:
        """A workflow key derived from the Idempotency-Key (None without one): the `key` of the job a create
        starts, so a create that runs again cannot start the job twice."""
        if self.key is None:
            return None
        return "idem-" + hashlib.sha256(self.key.encode()).hexdigest()[:40]

    async def respond(self, connection: AsyncConnection, create: Callable[[], Awaitable[Response]]) -> Response:
        """`create`'s response, or the stored one when this key already ran. `connection` is the tenant transaction
        `create` writes in, so the key commits with what it creates; call this before anything else in it."""
        if self.key is None:
            return await create()
        ids = {"tenant_id": self.identity.tenant.tenant_id, "key": self.key}
        if not await self._take(connection, ids):
            return await self._replay(connection, ids)
        response = await create()
        body = getattr(response, "body", None)
        if not isinstance(body, bytes | memoryview):
            raise TypeError("an idempotent create answers with a complete response, not a stream")
        if len(body) > MAX_RESPONSE:
            raise IdempotentResponseTooLarge(f"an idempotent response is at most {MAX_RESPONSE} bytes")
        if response.status_code >= 500:
            await connection.execute(_RELEASE, ids)  # a fault is not an answer to keep: the retry runs again
            return response
        headers = {name: response.headers[name] for name in _KEPT_HEADERS if name in response.headers}
        await connection.execute(
            _STORE, {**ids, "status": response.status_code, "headers": json.dumps(headers), "body": bytes(body)}
        )
        return response

    async def _take(self, connection: AsyncConnection, ids: dict[str, object]) -> bool:
        """Insert the key, or take over an expired one; False when a live key exists. Waits at most LOCK_WAIT for
        a create in flight with the same key."""
        previous = (await connection.execute(text("SELECT current_setting('lock_timeout')"))).scalar_one()
        await connection.execute(_LOCK_WAIT, {"wait": f"{int(LOCK_WAIT.total_seconds() * 1000)}ms"})
        try:
            took = await connection.execute(
                _TAKE, {**ids, "request_hash": self.request_hash, "ttl": TTL.total_seconds()}
            )
            taken = took.scalar() is not None
            if taken:  # within the same wait: the tenant's first keys may meet each other's purge row
                purge = {"kind": PURGE_KIND, "item": PURGE_ITEM, "ttl": TTL.total_seconds()}
                await connection.execute(_PURGE_DUE, {"tenant_id": ids["tenant_id"], **purge})
        except DBAPIError as exc:
            if getattr(exc.orig, "sqlstate", None) == _LOCK_NOT_AVAILABLE:
                raise IdempotencyKeyInUse("a request with this Idempotency-Key is still running") from None
            raise
        await connection.execute(_LOCK_WAIT, {"wait": previous})
        return taken

    async def _replay(self, connection: AsyncConnection, ids: dict[str, object]) -> Response:
        stored = (await connection.execute(_STORED, ids)).one()
        if bytes(stored.request_hash) != self.request_hash:
            raise IdempotencyKeyReused("this Idempotency-Key was used for another request")
        if stored.response_status is None:  # a create that committed without answering through respond
            raise IdempotencyKeyInUse("the request with this Idempotency-Key has no stored response")
        headers = {**stored.response_headers, REPLAYED: "true"}
        return Response(content=bytes(stored.response_body), status_code=stored.response_status, headers=headers)


@raises(InvalidIdempotencyKey, IdempotencyKeyReused, IdempotencyKeyInUse, IdempotentResponseTooLarge)
async def idempotency(request: Request, identity: Identity) -> IdempotentRequest:
    """The request's `Idempotency-Key` and digest. Declaring this dependency marks a POST as idempotent."""
    key = request.headers.get(HEADER)
    if key is not None and _KEY.fullmatch(key) is None:
        raise InvalidIdempotencyKey("an Idempotency-Key is 1 to 255 visible ASCII characters")
    digest = hashlib.sha256()
    content_type = request.headers.get("content-type", "")
    for part in (request.method, request.url.path, request.url.query, identity.user_id, content_type):
        digest.update(part.encode() + b"\x00")
    digest.update(await request.body())
    return IdempotentRequest(identity=identity, key=key, request_hash=digest.digest())


def not_idempotent(reason: str) -> Callable[[], Awaitable[None]]:
    """Marks a POST that takes no `Idempotency-Key`, with the reason (for example: it creates nothing)."""

    async def declared() -> None:
        return None

    declared.not_idempotent_reason = reason  # type: ignore[attr-defined]
    return declared
