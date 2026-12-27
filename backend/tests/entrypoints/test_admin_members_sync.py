"""The operator command that corrects a tenant's list of members (issue #511), with no network: arguments, outcomes and
exit codes. What it corrects is in tests/migrations/test_members_sync.py."""

from __future__ import annotations

from uuid import UUID

import pytest

from horizon.core.db_roles import IDENTITY
from horizon.core.settings import Settings
from horizon.entrypoints import admin
from horizon.modules.tenancy import api as tenancy

TENANT = UUID("01937a2b-0000-7000-8000-0000000000aa")
COMMAND = ["members-sync", "--tenant", str(TENANT)]


@pytest.mark.parametrize("accepts", [False, True])
def test_a_comparison_says_what_it_corrected(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], accepts: bool
) -> None:
    async def sync(settings: Settings, tenant_id: UUID, *, accept_losses: bool) -> tenancy.Synced:
        assert (settings.pg_user, tenant_id, accept_losses) == (IDENTITY, TENANT, accepts)
        return tenancy.Synced(members=12, corrections=3, lost_its_admins=True)

    monkeypatch.setattr(admin, "_sync_members", sync)
    assert admin.main([*COMMAND, *(["--accept-losses"] if accepts else [])]) == 0
    printed = capsys.readouterr()
    assert "12 member(s) compared, 3 corrected; audited" in printed.out
    assert "no tenant admin now" in printed.err


def test_a_closed_tenant_is_not_compared(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    async def sync(*_: object, **__: object) -> tenancy.Synced:
        return tenancy.Synced(members=0, closed=True)

    monkeypatch.setattr(admin, "_sync_members", sync)
    assert admin.main(COMMAND) == 0
    assert "nothing was compared" in capsys.readouterr().out


def test_a_refusal_exits_1_with_its_reason(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    async def sync(*_: object, **__: object) -> tenancy.Synced:
        raise tenancy.MembersSyncRefused("11 of 20 members would be lost")

    monkeypatch.setattr(admin, "_sync_members", sync)
    assert admin.main(COMMAND) == 1
    assert "members_sync_refused: 11 of 20 members would be lost" in capsys.readouterr().err
