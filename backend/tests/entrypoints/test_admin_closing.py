"""The operator commands that close and reopen a tenant (issue #461), with no network: arguments, role, outcomes and
exit codes. What they change is in tests/migrations/test_tenant_closing.py."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import pytest

from horizon.core.db_roles import OFFBOARD
from horizon.core.settings import Settings
from horizon.entrypoints import admin
from horizon.modules.tenancy import api as tenancy

TENANT = UUID("01937a2b-0000-7000-8000-000000000001")
CLOSE = ["tenant-close", "--tenant", str(TENANT), "--slug", "acme", "--reference", "REQ-1"]
REOPEN = ["tenant-reopen", "--tenant", str(TENANT), "--slug", "acme"]


def test_closing_says_until_when_it_can_be_undone(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def close(settings: Settings, tenant_id: UUID, slug: str, reference: str) -> tenancy.Closed:
        assert (settings.pg_user, tenant_id, slug, reference) == (OFFBOARD, TENANT, "acme", "REQ-1")
        at, after = datetime(2027, 1, 1, 9, tzinfo=UTC), datetime(2027, 1, 15, 9, tzinfo=UTC)
        return tenancy.Closed(tenancy.Closing(UUID(int=1), reference, at, after, None), members=3)

    monkeypatch.setattr(admin, "_close_tenant", close)
    assert admin.main(CLOSE) == 0
    out = capsys.readouterr().out
    assert "sessions of 3 member(s) ended; nothing was deleted" in out
    assert "from 2027-01-15 09:00 UTC; until then tenant-reopen undoes this" in out


@pytest.mark.parametrize(("reopened", "said"), [(True, "tenant reopened"), (False, "reopened before")])
def test_reopening_says_what_it_did(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], reopened: bool, said: str
) -> None:
    async def reopen(settings: Settings, tenant_id: UUID, slug: str) -> bool:
        assert (settings.pg_user, tenant_id, slug) == (OFFBOARD, TENANT, "acme")
        return reopened

    monkeypatch.setattr(admin, "_reopen_tenant", reopen)
    assert admin.main(REOPEN) == 0
    assert said in capsys.readouterr().out


@pytest.mark.parametrize("error", [tenancy.TenantSlugMismatch("not its slug"), tenancy.IdentityProviderRefused("no")])
def test_a_refused_closing_exits_1_with_its_reason(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], error: Exception
) -> None:
    async def close(*_: object) -> tenancy.Closed:
        raise error

    monkeypatch.setattr(admin, "_close_tenant", close)
    assert admin.main(CLOSE) == 1
    assert str(error) in capsys.readouterr().err


@pytest.mark.parametrize("missing", ["--slug", "--reference", "--tenant"])
def test_closing_needs_the_tenant_its_slug_and_a_reference(missing: str) -> None:
    at = CLOSE.index(missing)
    with pytest.raises(SystemExit) as exited:
        admin.main(CLOSE[:at] + CLOSE[at + 2 :])
    assert exited.value.code == 2
