"""The operator command that resets a local account's second factor (issue #194), with no network: arguments,
outcomes and exit codes. What it changes in Keycloak and the audit log is in
tests/migrations/test_second_factor_reset.py."""

from __future__ import annotations

from uuid import UUID

import pytest

from horizon.core.settings import Settings
from horizon.entrypoints import admin
from horizon.modules.tenancy import api as tenancy

USER = UUID("01937a2b-0000-7000-8000-0000000000aa")


def test_a_reset_says_how_many_credentials_it_deleted(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def reset(settings: Settings, user_id: UUID) -> tenancy.SecondFactorReset:
        assert user_id == USER
        return tenancy.SecondFactorReset(2, [UUID(int=1)])

    monkeypatch.setattr(admin, "_reset_second_factor", reset)
    assert admin.main(["reset-second-factor", "--user", str(USER)]) == 0
    assert "2 second-factor credential(s) deleted, sessions ended; audited in 1 tenant(s)" in capsys.readouterr().out


@pytest.mark.parametrize(
    "error",
    [
        tenancy.UserNotFound("no user"),
        tenancy.FederatedUser("federated"),
        tenancy.IdentityProviderUnavailable("down"),
        tenancy.IdentityProviderRefused("refused"),
    ],
    ids=["unknown user", "federated user", "keycloak down", "keycloak refused"],
)
def test_a_failed_reset_exits_1_with_its_reason(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], error: Exception
) -> None:
    async def reset(settings: Settings, user_id: UUID) -> tenancy.SecondFactorReset:
        raise error

    monkeypatch.setattr(admin, "_reset_second_factor", reset)
    assert admin.main(["reset-second-factor", "--user", str(USER)]) == 1
    assert str(error) in capsys.readouterr().err


@pytest.mark.parametrize("arguments", [["reset-second-factor", "--user", "alice"], ["reset-second-factor"]])
def test_a_bad_argument_changes_nothing(monkeypatch: pytest.MonkeyPatch, arguments: list[str]) -> None:
    async def never(*_: object) -> object:
        raise AssertionError("not called")

    monkeypatch.setattr(admin, "_reset_second_factor", never)
    with pytest.raises(SystemExit) as exited:
        admin.main(arguments)
    assert exited.value.code == 2
