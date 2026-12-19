"""The pure rules of Bridge Agents (issue #103): which certificate an agent accepts, and the tenant's quotas."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from horizon.modules.ingestion.domain.agents import (
    Agent,
    AgentQuotas,
    AgentStatus,
    InvalidAgent,
    QuotaExceeded,
    Usage,
    check_fingerprint,
    check_name,
    check_quotas,
    seconds_to_midnight,
)

NOW = datetime(2026, 12, 19, 22, 30, tzinfo=UTC)
CERT, OTHER = "a" * 64, "b" * 64
QUOTAS = AgentQuotas(open_uploads=2, daily_bytes=1_000)


def agent(status: AgentStatus = AgentStatus.ACTIVE, seen: datetime | None = None) -> Agent:
    return Agent(uuid.uuid4(), "plant 1", CERT, status, "1.0.0", NOW - timedelta(days=1), seen)


def test_an_agent_accepts_only_its_current_certificate_while_active() -> None:
    assert agent().accepts(CERT)
    assert not agent().accepts(OTHER)  # replaced by rotation, or someone else's
    assert not agent(AgentStatus.REVOKED).accepts(CERT)


def test_last_seen_is_written_at_most_once_a_minute() -> None:
    assert agent(seen=None).seen_due(NOW)
    assert not agent(seen=NOW - timedelta(seconds=30)).seen_due(NOW)
    assert agent(seen=NOW - timedelta(minutes=1)).seen_due(NOW)


def test_a_tenant_at_its_open_uploads_waits_a_minute() -> None:
    with pytest.raises(QuotaExceeded) as refused:
        check_quotas(QUOTAS, Usage(open_uploads=2, bytes_today=0), 1, NOW)

    assert (refused.value.quota, refused.value.retry_after) == ("open_uploads", 60)


def test_the_daily_bytes_quota_counts_the_new_upload_and_resets_at_midnight_utc() -> None:
    check_quotas(QUOTAS, Usage(open_uploads=0, bytes_today=600), 400, NOW)  # exactly the quota
    with pytest.raises(QuotaExceeded) as refused:
        check_quotas(QUOTAS, Usage(open_uploads=0, bytes_today=600), 401, NOW)

    assert (refused.value.quota, refused.value.retry_after) == ("daily_bytes", 90 * 60)


def test_seconds_to_midnight_are_never_zero() -> None:
    assert seconds_to_midnight(datetime(2026, 12, 19, 23, 59, 59, 999_999, tzinfo=UTC)) == 1


def test_quotas_and_records_reject_nonsense() -> None:
    with pytest.raises(ValueError, match="at least 1"):
        AgentQuotas(open_uploads=0, daily_bytes=1)
    with pytest.raises(InvalidAgent):
        check_name("  ")
    with pytest.raises(InvalidAgent):
        check_fingerprint("A" * 64)  # uppercase is not how fingerprints are stored
    assert check_name("  plant 1 ") == "plant 1"
