"""The operator command that asks for a trial tenant's sample data (issue #49), with no network: arguments, outcomes and
exit codes. What it asks for is in tests/migrations/test_sample_data.py."""

from __future__ import annotations

from uuid import UUID

import pytest

from horizon.core.db_roles import API
from horizon.core.settings import Settings
from horizon.entrypoints import admin
from horizon.modules.trials import api as trials

TENANT = UUID("01937a2b-0000-7000-8000-0000000000aa")
COMMAND = ["sample-load", "--tenant", str(TENANT)]


def test_the_command_asks_as_the_apis_role(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    asked: list[UUID] = []

    async def load(settings: Settings, tenant_id: UUID) -> None:
        assert settings.pg_user == API
        asked.append(tenant_id)

    monkeypatch.setattr(admin, "_load_sample", load)
    assert admin.main(COMMAND) == 0
    assert asked == [TENANT]
    assert "sample data asked for" in capsys.readouterr().out


def test_a_refusal_exits_1_with_its_reason(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    async def load(settings: Settings, tenant_id: UUID) -> None:
        raise trials.SampleDataRefused("the tenant has data of its own")

    monkeypatch.setattr(admin, "_load_sample", load)
    assert admin.main(COMMAND) == 1
    assert "sample_data_refused: the tenant has data of its own" in capsys.readouterr().err
