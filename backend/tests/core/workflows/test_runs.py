"""A tenant grant drives one run chain (horizon.core.workflows.runs), with the record in memory. The record in
PostgreSQL and the Temporal dev server are in tests/migrations/test_grant_runs.py."""

from __future__ import annotations

import asyncio
import base64
import os
import uuid
from dataclasses import replace

import pytest

from horizon.core.grants import GrantRejected, TenantGrant, TenantGrants
from horizon.core.platform.local_keys import LocalKeyService
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.runs import GrantRuns, grant_key

CONTEXT = TenantContext(uuid.uuid4())
GRANTS = TenantGrants(LocalKeyService(os.urandom(32)), "grants")


class Record:
    """The record as PostgreSQL keeps it: the first chain stays. Counts the round trips."""

    def __init__(self, *, fail: int = 0, delay: float = 0) -> None:
        self.owners: dict[bytes, str] = {}
        self.calls = 0
        self._fail = fail
        self._delay = delay

    async def __call__(self, context: TenantContext, grant: TenantGrant, digest: bytes, chain: str) -> str:
        self.calls += 1
        await asyncio.sleep(self._delay)
        if self._fail:
            self._fail -= 1
            raise ConnectionError("database down")
        return self.owners.setdefault(digest, chain)


def grant(key: str = "run-1") -> TenantGrant:
    return asyncio.run(GRANTS.issue(CONTEXT, f"t-{CONTEXT.tenant_id}:sample:{key}"))


def test_the_first_chain_owns_the_grant_and_another_is_rejected() -> None:
    runs = GrantRuns(Record())
    granted = grant()

    async def scenario() -> None:
        await runs.claim(CONTEXT, granted, "chain-a")
        await runs.claim(CONTEXT, granted, "chain-a")  # its later activities, retries, continue-as-new
        with pytest.raises(GrantRejected, match="another run"):
            await runs.claim(CONTEXT, granted, "chain-b")

    asyncio.run(scenario())


def test_the_owner_survives_the_worker_forgetting_it() -> None:
    record = Record()
    granted = grant()
    asyncio.run(GrantRuns(record).claim(CONTEXT, granted, "chain-a"))

    with pytest.raises(GrantRejected):  # another worker, or this one after a restart
        asyncio.run(GrantRuns(record).claim(CONTEXT, granted, "chain-b"))


def test_a_known_run_costs_no_round_trip() -> None:
    record = Record()
    runs = GrantRuns(record)
    granted = grant()

    async def scenario() -> list[bool]:
        return [await runs.claim(CONTEXT, granted, "chain-a") for _ in range(50)]

    asked = asyncio.run(scenario())

    assert asked == [True] + [False] * 49
    assert record.calls == 1


def test_concurrent_first_activities_share_one_round_trip() -> None:
    record = Record(delay=0.01)
    runs = GrantRuns(record)
    granted = grant()

    async def scenario() -> None:
        await asyncio.gather(*(runs.claim(CONTEXT, granted, "chain-a") for _ in range(20)))

    asyncio.run(scenario())

    assert record.calls == 1


def test_a_rejection_is_remembered_too() -> None:
    record = Record()
    record.owners[grant_key(granted := grant())] = "chain-a"
    runs = GrantRuns(record)

    async def scenario() -> None:
        for _ in range(3):
            with pytest.raises(GrantRejected):
                await runs.claim(CONTEXT, granted, "chain-b")

    asyncio.run(scenario())

    assert record.calls == 1


def test_a_failed_record_is_retried_not_remembered() -> None:
    record = Record(fail=1)
    runs = GrantRuns(record)
    granted = grant()

    async def scenario() -> None:
        with pytest.raises(ConnectionError):  # an ordinary, retried activity failure
            await runs.claim(CONTEXT, granted, "chain-a")
        await runs.claim(CONTEXT, granted, "chain-a")

    asyncio.run(scenario())

    assert record.calls == 2


def test_the_cache_is_bounded() -> None:
    record = Record()
    runs = GrantRuns(record, cache_size=2)
    grants = [grant(f"run-{n}") for n in range(3)]

    async def scenario() -> None:
        for granted in grants:
            await runs.claim(CONTEXT, granted, "chain-a")
        await runs.claim(CONTEXT, grants[0], "chain-a")  # the oldest was dropped: asked again

    asyncio.run(scenario())

    assert record.calls == 4


def test_another_encoding_of_the_mac_is_the_same_grant() -> None:
    granted = grant()
    unpadded = replace(granted, mac=base64.b64encode(base64.b64decode(granted.mac)).decode().rstrip("="))

    assert grant_key(unpadded) == grant_key(granted)
    assert grant_key(grant("run-2")) != grant_key(granted)
