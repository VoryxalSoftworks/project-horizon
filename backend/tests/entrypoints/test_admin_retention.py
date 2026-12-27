"""The operator commands of retention (issue #463), with no network: arguments, output and exit codes. What they read
and write is in tests/migrations/test_retention_commands.py."""

from __future__ import annotations

from uuid import UUID

import pytest

from horizon.core.db_roles import API
from horizon.core.settings import Settings
from horizon.entrypoints import admin

TENANT = UUID("01937a2b-0000-7000-8000-000000000001")
HOLD = ["retention-hold", "--tenant", str(TENANT)]


def test_the_preview_prints_a_line_for_each(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def preview(settings: Settings, tenant_id: UUID) -> list[str]:
        assert (settings.pg_user, tenant_id) == (API, TENANT)
        return ["run a 2025-01-01 due", "plan b 2024-01-01 no_period"]

    monkeypatch.setattr(admin, "_preview_retention", preview)
    assert admin.main(["retention-preview", "--tenant", str(TENANT)]) == 0
    assert capsys.readouterr().out.splitlines() == ["run a 2025-01-01 due", "plan b 2024-01-01 no_period"]


@pytest.mark.parametrize(
    ("option", "reference", "changed", "said"),
    [
        (["--reference", "REQ-1"], "REQ-1", True, "retention held; audited"),
        (["--reference", "REQ-1"], "REQ-1", False, "was held before"),
        (["--release"], None, True, "retention released; audited"),
        (["--release"], None, False, "was released before"),
    ],
)
def test_a_hold_says_what_it_did(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    option: list[str],
    reference: str | None,
    changed: bool,
    said: str,
) -> None:
    async def hold(settings: Settings, tenant_id: UUID, given: str | None) -> bool:
        assert (settings.pg_user, tenant_id, given) == (API, TENANT, reference)
        return changed

    monkeypatch.setattr(admin, "_hold_retention", hold)
    assert admin.main([*HOLD, *option]) == 0
    assert said in capsys.readouterr().out


@pytest.mark.parametrize("option", [[], ["--reference", "REQ-1", "--release"]])
def test_a_hold_is_made_or_released(option: list[str]) -> None:
    with pytest.raises(SystemExit):
        admin.main([*HOLD, *option])


@pytest.mark.parametrize(("given", "expected"), [([], None), (["7"], 7), (["plan"], "plan")])
def test_the_contracts_period_reaches_the_plan(
    monkeypatch: pytest.MonkeyPatch, given: list[str], expected: int | str | None
) -> None:
    seen: list[object] = []

    async def put(_: Settings, *arguments: object) -> None:
        seen.append(arguments)

    monkeypatch.setattr(admin, "_set_plan", put)
    option = ["--frozen-plan-years", *given] if given else []
    assert admin.main(["set-plan", "--tenant", str(TENANT), "--plan", "enterprise", *option]) == 0
    assert seen == [(TENANT, "enterprise", None, expected, None)]
    assert admin.main(["set-plan", "--tenant", str(TENANT), "--plan", "enterprise", "--planner-seats-limit", "40"]) == 0
    assert seen[1:] == [(TENANT, "enterprise", None, None, 40)]
