"""The operator commands `outbox-redrive` and `outbox-parked` (issue #303), with no network: arguments, outcomes and
exit codes. What they change in the database and the audit log is in tests/migrations/test_outbox_redrive.py."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from uuid import UUID

import pytest

from horizon.core.settings import Settings
from horizon.entrypoints import admin

TENANT = UUID("01937a2b-0000-7000-8000-000000000001")
OTHER = UUID("01937a2b-0000-7000-8000-000000000002")


@pytest.mark.parametrize("topic", [None, "forecasting.run_completed"])
def test_a_redrive_says_how_many_events_of_each_topic_are_pending_again(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], topic: str | None
) -> None:
    async def redrive(settings: Settings, tenant_id: UUID, only: str | None) -> dict[str, int]:
        assert (tenant_id, only) == (TENANT, topic)
        return {"forecasting.run_completed": 3}

    monkeypatch.setattr(admin, "_redrive_outbox", redrive)
    more = [] if topic is None else ["--topic", topic]
    assert admin.main(["outbox-redrive", "--tenant", str(TENANT), *more]) == 0
    assert capsys.readouterr().out == "forecasting.run_completed: 3 event(s) pending again\n"


def test_a_malformed_topic_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def never(*_: object) -> dict[str, int]:
        raise AssertionError("not called")

    monkeypatch.setattr(admin, "_redrive_outbox", never)
    with pytest.raises(SystemExit) as exited:
        admin.main(["outbox-redrive", "--tenant", str(TENANT), "--topic", "Not a topic"])
    assert exited.value.code == 2


def test_parked_counts_take_tenants_from_arguments_and_a_file(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    async def count(settings: Settings, tenant_ids: Sequence[UUID]) -> list[tuple[UUID, int]]:
        return [(tenant_id, index) for index, tenant_id in enumerate(tenant_ids)]

    monkeypatch.setattr(admin, "_count_parked", count)
    listed = tmp_path / "tenants.txt"
    listed.write_text(f"{OTHER}\n", encoding="utf-8")
    assert admin.main(["outbox-parked", "--tenant", str(TENANT), "--tenants-file", str(listed)]) == 0
    assert capsys.readouterr().out.splitlines() == [f"{TENANT} 0", f"{OTHER} 1"]


@pytest.mark.parametrize(
    ("content", "said"), [("", "name tenants with --tenant"), ("acme\n", "is not a tenant id")], ids=["none", "bad id"]
)
def test_parked_counts_need_tenant_ids(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, content: str, said: str
) -> None:
    listed = tmp_path / "tenants.txt"
    listed.write_text(content, encoding="utf-8")
    assert admin.main(["outbox-parked", "--tenants-file", str(listed)]) == 2
    assert said in capsys.readouterr().err
