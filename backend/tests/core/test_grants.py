"""Signed tenant grants (ADR-0016, 08 §4.1): a grant verifies only for its workflow, unchanged and in time."""

from __future__ import annotations

import asyncio
import os
import uuid
from dataclasses import replace

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from horizon.core.grants import (
    CLOCK_SKEW,
    MAX_TTL,
    GrantRejected,
    TenantGrant,
    TenantGrants,
    tenant_grants_from_settings,
)
from horizon.core.platform.key_service import KeyServiceError
from horizon.core.platform.local_keys import LocalKeyService
from horizon.core.settings import load_settings
from horizon.core.tenancy import TenantContext

TENANT = TenantContext(uuid.uuid4())
OTHER = TenantContext(uuid.uuid4())
NOW = 1_800_000_000.0
WORKFLOW = f"t-{TENANT.tenant_id}:sample:run-1"


class CountingKeys(LocalKeyService):
    def __init__(self) -> None:
        super().__init__(os.urandom(32))
        self.verifications = 0

    async def verify(self, key_ref: str, message: bytes, mac: bytes) -> bool:
        self.verifications += 1
        return await super().verify(key_ref, message, mac)


def grants(keys: LocalKeyService | None = None, now: float = NOW) -> TenantGrants:
    return TenantGrants(keys or CountingKeys(), "grants", clock=lambda: now)


def issue(service: TenantGrants, context: TenantContext = TENANT, workflow: str = WORKFLOW) -> TenantGrant:
    return asyncio.run(service.issue(context, workflow))


def verify(service: TenantGrants, grant: object, workflow: str | None = WORKFLOW) -> TenantContext:
    return asyncio.run(service.verify(grant, workflow_id=workflow))


def test_a_grant_verifies_into_its_tenant_context() -> None:
    service = grants()
    assert verify(service, issue(service)) == TENANT


@pytest.mark.parametrize(
    "change",
    [
        {"tenant_id": str(OTHER.tenant_id), "workflow_id": f"t-{OTHER.tenant_id}:sample:run-1"},
        {"workflow_id": f"t-{TENANT.tenant_id}:sample:run-2"},
        {"issued_at": int(NOW) - 10},
        {"expires_at": int(NOW) + 3600 * 48},
        {"version": 2},
    ],
)
def test_a_tampered_grant_fails_closed(change: dict[str, object]) -> None:
    service = grants()
    tampered = replace(issue(service), **change)  # type: ignore[arg-type]

    with pytest.raises(GrantRejected):
        verify(service, tampered, str(change.get("workflow_id", WORKFLOW)))


def test_a_mac_from_another_key_fails() -> None:
    forged = issue(grants())  # another key service: another secret
    with pytest.raises(GrantRejected):
        verify(grants(), forged)


@pytest.mark.parametrize("mac", ["", "not base64!", "AAAA", "A" * 44])
def test_a_malformed_mac_fails(mac: str) -> None:
    service = grants()
    with pytest.raises(GrantRejected):
        verify(service, replace(issue(service), mac=mac))


def test_a_grant_replayed_on_another_workflow_fails() -> None:
    service = grants()
    with pytest.raises(GrantRejected, match="another workflow"):
        verify(service, issue(service), f"t-{TENANT.tenant_id}:sample:run-2")
    with pytest.raises(GrantRejected):
        verify(service, issue(service), None)  # not inside a workflow


def test_a_grant_expires() -> None:
    grant = issue(grants())
    keys = CountingKeys()
    with pytest.raises(GrantRejected, match="expired"):
        verify(TenantGrants(keys, "grants", clock=lambda: grant.expires_at), grant)
    assert keys.verifications == 0  # the cheap checks run before the key service


def test_a_grant_from_the_future_fails_beyond_the_clock_skew() -> None:
    keys = CountingKeys()
    grant = asyncio.run(TenantGrants(keys, "grants", clock=lambda: NOW + 3600).issue(TENANT, WORKFLOW))

    with pytest.raises(GrantRejected):
        verify(TenantGrants(keys, "grants", clock=lambda: NOW), grant)
    skewed = TenantGrants(keys, "grants", clock=lambda: NOW + 3600 - CLOCK_SKEW.total_seconds())
    assert verify(skewed, grant) == TENANT


def test_issue_refuses_long_lives_and_foreign_workflow_ids() -> None:
    service = grants()
    with pytest.raises(ValueError):
        asyncio.run(service.issue(TENANT, WORKFLOW, MAX_TTL * 2))
    with pytest.raises(ValueError):
        asyncio.run(service.issue(TENANT, f"t-{OTHER.tenant_id}:sample:run-1"))


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {"tenant_id": "x"},
        "grant",
    ],
)
def test_anything_but_a_grant_fails(bad: object) -> None:
    with pytest.raises(GrantRejected):
        verify(grants(), bad)


@pytest.mark.parametrize(
    "change",
    [
        {"version": True},  # a bool is not an int: one reading of the message only
        {"issued_at": float(NOW)},
        {"tenant_id": str(TENANT.tenant_id).upper()},
        {"workflow_id": WORKFLOW + "\nexpires_at"},
    ],
)
def test_a_grant_must_be_well_formed(change: dict[str, object]) -> None:
    service = grants()
    with pytest.raises(GrantRejected):
        verify(service, replace(issue(service), **change))  # type: ignore[arg-type]


def test_a_verified_grant_costs_one_key_service_call_per_worker() -> None:
    keys = CountingKeys()
    service = grants(keys)
    grant = issue(service)

    for _ in range(5):
        verify(service, grant)

    assert keys.verifications == 1


def test_failures_are_never_remembered() -> None:
    keys = CountingKeys()
    service = grants(keys)
    forged = replace(issue(service), mac=issue(grants()).mac)

    for _ in range(3):
        with pytest.raises(GrantRejected):
            verify(service, forged)

    assert keys.verifications == 3


def test_the_cache_still_checks_the_workflow_and_the_expiry() -> None:
    keys = CountingKeys()
    grant = issue(grants(keys))
    service = TenantGrants(keys, "grants", clock=lambda: NOW)
    verify(service, grant)

    with pytest.raises(GrantRejected):
        verify(service, grant, f"t-{TENANT.tenant_id}:sample:other")
    service._clock = lambda: float(grant.expires_at)
    with pytest.raises(GrantRejected):
        verify(service, grant)


def test_the_cache_is_bounded() -> None:
    keys = CountingKeys()
    service = TenantGrants(keys, "grants", clock=lambda: NOW, cache_size=2)
    issued = [issue(service, workflow=f"t-{TENANT.tenant_id}:sample:run-{n}") for n in range(3)]
    for grant in issued:
        verify(service, grant, grant.workflow_id)

    assert len(service._verified) == 2
    verify(service, issued[0], issued[0].workflow_id)  # evicted: verified again
    assert keys.verifications == 4


def test_a_key_service_outage_is_not_a_rejection() -> None:
    class Down(CountingKeys):
        async def verify(self, key_ref: str, message: bytes, mac: bytes) -> bool:
            raise KeyServiceError("unreachable")

    grant = issue(grants())
    with pytest.raises(KeyServiceError):  # retried by Temporal, unlike GrantRejected
        verify(TenantGrants(Down(), "grants", clock=lambda: NOW), grant)


def test_grants_need_a_key_service_and_a_grant_key(monkeypatch: pytest.MonkeyPatch) -> None:
    assert tenant_grants_from_settings(load_settings()) is not None  # local defaults
    monkeypatch.setenv("HORIZON_GRANT_KEY", "")
    monkeypatch.delenv("HORIZON_GRANT_KEY")
    monkeypatch.setenv("HORIZON_ENVIRONMENT", "staging")
    assert tenant_grants_from_settings(load_settings()) is None  # deployed, nothing configured: fails closed


def test_a_grant_is_bound_to_the_workflow_type_its_id_names() -> None:
    service = grants()
    grant = issue(service)  # kind "sample"

    assert asyncio.run(service.verify(grant, workflow_id=WORKFLOW, workflow_type="sample")) == TENANT
    with pytest.raises(GrantRejected, match="workflow type"):
        asyncio.run(service.verify(grant, workflow_id=WORKFLOW, workflow_type="export"))


def test_concurrent_checks_of_a_new_grant_share_one_key_service_call() -> None:
    class Slow(CountingKeys):
        async def verify(self, key_ref: str, message: bytes, mac: bytes) -> bool:
            await asyncio.sleep(0.01)
            return await super().verify(key_ref, message, mac)

    keys = Slow()
    service = grants(keys)
    grant = issue(service)

    async def fan_out() -> list[TenantContext]:
        return list(await asyncio.gather(*(service.verify(grant, workflow_id=WORKFLOW) for _ in range(50))))

    assert asyncio.run(fan_out()) == [TENANT] * 50
    assert keys.verifications == 1


def test_a_cancelled_check_does_not_cancel_the_others() -> None:
    class Slow(CountingKeys):
        async def verify(self, key_ref: str, message: bytes, mac: bytes) -> bool:
            await asyncio.sleep(0.02)
            return await super().verify(key_ref, message, mac)

    service = grants(Slow())
    grant = issue(service)

    async def scenario() -> TenantContext:
        first = asyncio.ensure_future(service.verify(grant, workflow_id=WORKFLOW))
        second = asyncio.ensure_future(service.verify(grant, workflow_id=WORKFLOW))
        await asyncio.sleep(0)
        first.cancel()
        return await second

    assert asyncio.run(scenario()) == TENANT


def test_a_remembered_grant_is_checked_again_after_an_hour() -> None:
    keys = CountingKeys()
    now = [NOW]
    service = TenantGrants(keys, "grants", clock=lambda: now[0])
    grant = issue(service)
    verify(service, grant)

    now[0] += 3600  # the key could have been disabled since
    verify(service, grant)

    assert keys.verifications == 2


def test_a_grant_lives_at_least_a_minute() -> None:
    from datetime import timedelta

    with pytest.raises(ValueError):
        asyncio.run(grants().issue(TENANT, WORKFLOW, timedelta(seconds=30)))


def test_the_worker_can_check_its_key_at_start() -> None:
    class Down(CountingKeys):
        async def verify(self, key_ref: str, message: bytes, mac: bytes) -> bool:
            raise KeyServiceError("AccessDeniedException")

    asyncio.run(grants().check_key())  # a reachable key: no error, whatever the probe's MAC
    with pytest.raises(KeyServiceError):
        asyncio.run(TenantGrants(Down(), "grants").check_key())


def test_each_verification_is_a_span_without_values(spans: InMemorySpanExporter) -> None:
    service = grants()
    grant = issue(service)
    verify(service, grant)
    verify(service, grant)
    with pytest.raises(GrantRejected):
        verify(service, grant, f"t-{TENANT.tenant_id}:sample:other")

    finished = [span for span in spans.get_finished_spans() if span.name == "grants.verify"]
    assert [dict(span.attributes or {}) for span in finished] == [
        {"grants.key_service": True, "grants.outcome": "accepted"},
        {"grants.key_service": False, "grants.outcome": "accepted"},
        {"grants.outcome": "rejected", "grants.reason": "the grant is for another workflow"},
    ]


def test_a_remembered_grant_costs_about_200_bytes() -> None:
    import tracemalloc

    service = grants()
    workflows = [f"t-{TENANT.tenant_id}:sample:run-{n}" for n in range(2_000)]

    async def remember_all() -> int:  # one event loop: thousands of asyncio.run calls are slow on Windows
        issued = [await service.issue(TENANT, workflow) for workflow in workflows]
        tracemalloc.start()
        for grant in issued:
            await service.verify(grant, workflow_id=grant.workflow_id)
        snapshot = tracemalloc.take_snapshot().filter_traces([tracemalloc.Filter(True, "*horizon*core*grants.py")])
        tracemalloc.stop()
        return sum(stat.size for stat in snapshot.statistics("filename"))  # what grants.py still holds: the cache

    kept = asyncio.run(remember_all())

    assert len(service._verified) == 2_000
    assert kept / 2_000 < 300  # CACHE_SIZE = 100 000 stays within about 20-30 MB per worker
