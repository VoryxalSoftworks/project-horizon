"""The operator commands that end a user's access (issue #195), with no network: arguments, outcomes and exit codes.
What they change in Keycloak and the audit log is in tests/migrations/test_access_revocation.py."""

from __future__ import annotations

from uuid import UUID

import pytest

from horizon.core.settings import Settings
from horizon.entrypoints import admin
from horizon.modules.tenancy import api as tenancy

USER = UUID("01937a2b-0000-7000-8000-0000000000aa")
TENANT = UUID("01937a2b-0000-7000-8000-000000000001")
OTHER = UUID("01937a2b-0000-7000-8000-000000000002")


def test_deactivating_prints_how_many_tenants_were_audited(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def deactivate(settings: Settings, user_id: UUID) -> tenancy.Deactivation:
        assert user_id == USER
        return tenancy.Deactivation([TENANT, OTHER], without_admin=[TENANT], unchecked=[OTHER])

    monkeypatch.setattr(admin, "_deactivate_user", deactivate)
    assert admin.main(["deactivate-user", "--user", str(USER)]) == 0
    said = capsys.readouterr()
    assert "audited in 2 tenant(s)" in said.out
    assert f"tenant {TENANT} has no tenant admin now" in said.err
    assert f"tenant {OTHER} may have no tenant admin now" in said.err


@pytest.mark.parametrize(("removed", "said"), [(True, "member removed"), (False, "not a member")])
def test_removing_says_whether_there_was_a_membership(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], removed: bool, said: str
) -> None:
    async def remove(settings: Settings, tenant_id: UUID, user_id: UUID) -> bool:
        assert (tenant_id, user_id) == (TENANT, USER)
        return removed

    monkeypatch.setattr(admin, "_remove_member", remove)
    assert admin.main(["remove-member", "--tenant", str(TENANT), "--user", str(USER)]) == 0
    assert said in capsys.readouterr().out


@pytest.mark.parametrize(
    "error",
    [
        tenancy.UserNotFound("no user"),
        tenancy.ManagedMember("managed"),
        tenancy.LastTenantAdmin("the last"),
        tenancy.IdentityProviderUnavailable("down"),
        tenancy.IdentityProviderRefused("refused"),
    ],
    ids=["unknown user", "managed member", "last admin", "keycloak down", "keycloak refused"],
)
def test_a_failed_revocation_exits_1_with_its_reason(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], error: Exception
) -> None:
    async def remove(settings: Settings, tenant_id: UUID, user_id: UUID) -> bool:
        raise error

    monkeypatch.setattr(admin, "_remove_member", remove)
    assert admin.main(["remove-member", "--tenant", str(TENANT), "--user", str(USER)]) == 1
    assert str(error) in capsys.readouterr().err


@pytest.mark.parametrize(
    "arguments",
    [["deactivate-user", "--user", "alice"], ["remove-member", "--user", str(USER)]],
    ids=["not a user id", "no tenant"],
)
def test_a_bad_argument_changes_nothing(monkeypatch: pytest.MonkeyPatch, arguments: list[str]) -> None:
    async def never(*_: object) -> object:
        raise AssertionError("not called")

    monkeypatch.setattr(admin, "_deactivate_user", never)
    monkeypatch.setattr(admin, "_remove_member", never)
    with pytest.raises(SystemExit) as exited:
        admin.main(arguments)
    assert exited.value.code == 2
