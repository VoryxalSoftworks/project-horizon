"""Each tenant grant drives one workflow run chain: the one its starter started (08 §4.1).

A grant names one workflow id, but Temporal lets a principal with start rights start that id again (reuse
policy `ALLOW_DUPLICATE`, `TERMINATE_EXISTING`, or once the old run left retention). A copy of a grant from a
workflow's history would then drive the new run, with other input, until the grant expires. So the starter
records the chain it started in `platform.grant_runs`, keyed by the grant, before `start_tenant_workflow`
returns (`StartedRuns`). Every activity must run in that chain; another chain fails closed (`GrantRuns`).

The chain is Temporal's `first_execution_run_id`: continue-as-new, a workflow retry and a cron run keep it,
and a new start gets a new one. The worker's workflow interceptor puts it in each activity's header from
`workflow.info()`, which a workflow's input cannot change (interceptor.py).

The starter's record never fails a start: the workflow runs already. If it cannot be written within
`RECORD_TIMEOUT` (the database is down), or an activity runs before it commits, the first activity that runs
with the grant records its own chain, atomically. The first record stays, whoever wrote it: only in those cases
could a copy that runs an activity first own the grant, and the honest run would fail closed. The payload codec
keeps grants out of readable history (08 §4.2).

A grant's key is its signed message, which names the workflow id and the second it was issued: two grants for
one id issued in one second share a key, and only the first chain runs. An honest start does not make that
second grant: an id runs once, or, with `reuse_id` (conventions.py), again only at a later look of the scheduler.
If it did, the second run would fail closed and the next look would start another.

Cost: each worker remembers the owner of every grant it has asked about (bounded, like verified grants), and
concurrent first activities of one grant share one query, so a run costs one database round trip per worker,
not one per activity. A database outage is an ordinary, retried failure.

A daily purge deletes the records of expired grants (grant_runs_purge.py).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from sqlalchemy import text

from horizon.core.grants import CACHE_SIZE, GrantRejected, TenantGrant
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork

# What records a grant's chain: (context, grant, digest, chain) → the chain that owns the grant, which is
# `chain` when this call recorded it first.
Record = Callable[[TenantContext, TenantGrant, bytes, str], Awaitable[str]]
# What inserts a started run's chain, unless the grant has one: (context, grant, digest, chain).
Insert = Callable[[TenantContext, TenantGrant, bytes, str], Awaitable[None]]

RECORD_TIMEOUT = timedelta(
    seconds=2
)  # how long a start waits for its record; closing a stalled connection can add as much

# The pool settings of a process that starts a workflow while it holds a connection of its main pool: the records get a
# pool of their own, or enough such starts would all wait for each other.
START_RECORDS_POOL = {"pg_pool_size": 2, "pg_pool_max_overflow": 0}

logger = logging.getLogger("horizon.workflows.grants")

_CLAIM = text(
    """
    INSERT INTO platform.grant_runs (tenant_id, grant_digest, first_run_id, expires_at)
    VALUES (:tenant_id, :digest, :chain, :expires_at)
    ON CONFLICT (tenant_id, grant_digest) DO NOTHING
    RETURNING first_run_id
    """
)
# A separate statement: under READ COMMITTED it sees the row a concurrent claim committed while this one waited.
_OWNER = text("SELECT first_run_id FROM platform.grant_runs WHERE tenant_id = :tenant_id AND grant_digest = :digest")

# The starter's record. It names no conflict target and returns nothing: either would need SELECT, and the
# starters' roles (`api_rt`, `ingest_rt`) hold INSERT only.
_START = text(
    """
    INSERT INTO platform.grant_runs (tenant_id, grant_digest, first_run_id, expires_at)
    VALUES (:tenant_id, :digest, :chain, :expires_at)
    ON CONFLICT DO NOTHING
    """
)


def _row(context: TenantContext, grant: TenantGrant, digest: bytes, chain: str) -> dict[str, object]:
    return {
        "tenant_id": context.tenant_id,
        "digest": digest,
        "chain": chain,
        "expires_at": datetime.fromtimestamp(grant.expires_at, UTC),
    }


def grant_key(grant: TenantGrant) -> bytes:
    """A grant's key in the record: a digest of the signed message. Not of the MAC's text, so another encoding
    of the same MAC is the same grant."""
    return hashlib.sha256(grant.message()).digest()


class StartedRuns:
    """The starter's side: records the chain of each run it started."""

    def __init__(self, insert: Insert, *, timeout: timedelta = RECORD_TIMEOUT) -> None:
        self._insert = insert
        self._timeout = timeout

    @classmethod
    def in_postgres(cls, unit_of_work: UnitOfWork) -> StartedRuns:
        async def insert(context: TenantContext, grant: TenantGrant, digest: bytes, chain: str) -> None:
            async with unit_of_work.transaction(context) as connection:
                await connection.execute(_START, _row(context, grant, digest, chain))

        return cls(insert)

    async def record(self, context: TenantContext, grant: TenantGrant, chain: str | None) -> None:
        """Record that `grant`, issued for `context`, drives the run chain `chain` just started. Never raises for
        a failed record: the run has started, and its first activity records the chain instead."""
        try:
            if chain is None:
                raise ValueError("the start returned no run id")
            async with asyncio.timeout(self._timeout.total_seconds()):
                await self._insert(context, grant, grant_key(grant), chain)
        except Exception as exc:
            # The error's type only: its message could name the tenant.
            logger.warning("the started run was not recorded", extra={"error": type(exc).__name__})


class GrantRuns:
    """The worker's side: checks each activity's chain."""

    def __init__(self, record: Record, *, cache_size: int = CACHE_SIZE) -> None:
        self._record = record
        self._cache_size = cache_size
        self._owners: OrderedDict[bytes, str] = OrderedDict()  # grant key → the chain that owns it
        self._asking: dict[bytes, asyncio.Future[str]] = {}  # records in flight

    @classmethod
    def in_postgres(cls, unit_of_work: UnitOfWork) -> GrantRuns:
        async def record(context: TenantContext, grant: TenantGrant, digest: bytes, chain: str) -> str:
            params = _row(context, grant, digest, chain)
            async with unit_of_work.transaction(context) as connection:
                owner = (await connection.execute(_CLAIM, params)).scalar_one_or_none()
                if owner is None:
                    owner = (await connection.execute(_OWNER, params)).scalar_one()
            return str(owner)

        return cls(record)

    async def claim(self, context: TenantContext, grant: TenantGrant, chain: str) -> bool:
        """Check that `grant`, verified for `context`, drives the run chain `chain`, recording it when the grant
        is new. Returns whether the record was asked (False: the owner was remembered). Raises `GrantRejected`
        when another chain owns the grant."""
        key = grant_key(grant)
        owner = self._owners.get(key)
        asked = owner is None
        if owner is None:
            # Single flight: the first activities of a run on a worker make one query, not one each. The query is
            # its own task, shielded, so a cancelled activity never cancels the others'.
            asking = self._asking.get(key)
            if asking is None:
                asking = asyncio.ensure_future(self._record(context, grant, key, chain))
                self._asking[key] = asking
                asking.add_done_callback(lambda done: self._settle(key, done))
            owner = await asyncio.shield(asking)
        else:
            self._owners.move_to_end(key)
        if owner != chain:
            raise GrantRejected("the grant is bound to another run")
        return asked

    def _settle(self, key: bytes, done: asyncio.Future[str]) -> None:
        del self._asking[key]
        if done.cancelled() or done.exception() is not None:
            return  # failures are never remembered
        self._owners[key] = done.result()  # an owner never changes: remembering it is always right
        self._owners.move_to_end(key)
        if len(self._owners) > self._cache_size:
            self._owners.popitem(last=False)
