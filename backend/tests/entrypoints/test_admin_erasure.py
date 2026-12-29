"""The operator commands that preview and make the erasure of a closed tenant (issue #462), with no network: arguments,
role, what they print and exit codes. What they erase is in tests/migrations/test_tenant_erasure_stack.py."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path
from uuid import UUID

import pytest

from horizon.core.clickhouse import UNREACHABLE, ClickHouseError
from horizon.core.db_roles import API, OFFBOARD
from horizon.core.settings import Settings
from horizon.entrypoints import admin
from horizon.modules.tenancy import api as tenancy
from horizon.modules.tenancy.domain.certificate import Facts, certificate

TENANT, CLOSING = UUID("01937a2b-0000-7000-8000-000000000001"), UUID("01937a2b-0000-7000-8000-000000000002")
AT = datetime(2027, 1, 15, 9, tzinfo=UTC)
ERASE = ["tenant-erase", "--tenant", str(TENANT), "--slug", "acme", "--reference", "REQ-1", "--closing", str(CLOSING)]
PREVIEW = ["tenant-erase-preview", "--tenant", str(TENANT)]
ERASURE = tenancy.Erasure(CLOSING, AT, {}, AT, AT)


@pytest.mark.parametrize("now", [{"clickhouse": 12, "lake": 3}, {}])
def test_erasing_says_what_went(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], now: dict[str, int]
) -> None:
    async def erase(settings: Settings, *named: object) -> tenancy.Erased:
        assert (settings.pg_user, *named) == (OFFBOARD, TENANT, "acme", "REQ-1", CLOSING)
        return tenancy.Erased(ERASURE, now)

    monkeypatch.setattr(admin, "_erase_tenant", erase)
    assert admin.main(ERASE) == 0
    out = capsys.readouterr().out
    assert ("clickhouse: 12 erased" in out) is bool(now)
    assert ("nothing of the tenant was left" in out) is not bool(now)
    assert "nothing is left since 2027-01-15 09:00 UTC" in out


@pytest.mark.parametrize("missing", ["--tenant", "--slug", "--reference", "--closing"])
def test_erasing_needs_every_identifier(missing: str) -> None:
    at = ERASE.index(missing)
    with pytest.raises(SystemExit) as exited:
        admin.main(ERASE[:at] + ERASE[at + 2 :])
    assert exited.value.code == 2


@pytest.mark.parametrize(
    "error", [tenancy.ErasureRefused("the tenant is on hold"), ClickHouseError(UNREACHABLE, "ConnectError")]
)
def test_a_refused_or_stopped_erasure_exits_1_with_its_reason(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], error: Exception
) -> None:
    async def erase(*_: object) -> tenancy.Erased:
        raise error

    monkeypatch.setattr(admin, "_erase_tenant", erase)
    assert admin.main(ERASE) == 1
    assert str(error) in capsys.readouterr().err


@pytest.mark.parametrize("refusals", [(), ("the tenant is on hold",)])
def test_the_preview_lists_what_is_held_and_every_refusal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], refusals: tuple[str, ...]
) -> None:
    async def preview(settings: Settings, tenant_id: UUID) -> tenancy.ErasurePreview:
        assert (settings.pg_user, tenant_id) == (OFFBOARD, TENANT)
        tenant = tenancy.Tenant(TENANT, "acme", "Acme", "closing", AT)
        held = {"clickhouse": {"forecast": 7, "plan_edits": 0}}
        return tenancy.ErasurePreview(tenant, tenancy.Closing(CLOSING, "REQ-1", AT, AT, None), None, held, refusals)

    monkeypatch.setattr(admin, "_preview_erasure", preview)
    assert admin.main(PREVIEW) == bool(refusals)
    out = capsys.readouterr().out
    assert f"closing {CLOSING}, reference REQ-1" in out
    assert 'clickhouse: {"forecast": 7}' in out
    assert ("refused: the tenant is on hold" in out) is bool(refusals)
    assert ("FOR GOOD" in out) is not bool(refusals)


CERTIFY = ["tenant-certify", "--tenant", str(TENANT), "--slug", "acme", "--reference", "REQ-1", "--output"]


def test_a_certificate_is_written_to_a_new_file_and_never_over_another(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    issued = tenancy.Certificate(_document(), "ab" * 32)

    async def certify(settings: Settings, *named: object) -> tenancy.Certificate:
        assert (settings.pg_user, settings.audit_bucket, *named) == (
            OFFBOARD,
            "horizon-audit-local",
            TENANT,
            "acme",
            "REQ-1",
        )
        return issued

    monkeypatch.setattr(admin, "_certify_tenant", certify)
    output = tmp_path / "certificado.txt"
    assert admin.main([*CERTIFY, str(output)]) == 0
    said = capsys.readouterr().out
    assert issued.sha256 in said and "audit-seal" in said
    written = output.read_text(encoding="utf-8")
    assert "Cliente: Acme (acme)" in written and "forecast: 7" in written
    assert "Endereço IP e navegador no registro de auditoria: até 15/07/2027" in written
    assert "Um bloqueio (CASE-1) mantém esses registros por mais tempo" in written
    assert "existir até 20/02/2027" in written

    assert admin.main([*CERTIFY, str(output)]) == 1
    assert output.read_text(encoding="utf-8") == written


def _document() -> bytes:
    held = {"clickhouse": {"forecast": 7, "plan_edits": 0}, "lake": {"raw": {"objects": 2, "bytes": 10}}}
    kept = {"audit.events": 3, "billing.usage_daily": 2, "tenancy.retention_holds": 1, "tenancy.closings": 0}
    kept |= {"billing.invoices": 1}
    facts = Facts(kept, date(2026, 12, 31), date(2027, 1, 16), datetime(2027, 7, 15, tzinfo=UTC), "CASE-1")
    return certificate(
        tenancy.Tenant(TENANT, "acme", "Acme", "erasing", AT),
        tenancy.Closing(CLOSING, "REQ-1", AT, AT, None),
        tenancy.Erasure(CLOSING, AT, held, AT, AT),
        facts,
        issued_at=datetime(2027, 1, 24, 9, tzinfo=UTC),
    )


def test_a_certificate_dates_the_end_of_each_thing_kept() -> None:
    said = json.loads(_document())
    until = {each["what"]: each["until"] for each in said["kept"]}
    assert until == {
        "audit.events": "2032-02-01",  # 5 years after the end of January 2027, the month of its last event
        "billing.invoices": "2032-02-01",  # that of December, due in January
        "billing.usage_daily": "2032-01-01",  # and of December 2026
        "tenancy.retention_holds": None,
    }
    assert said["backups_until"] == "2027-02-20"  # 35 days after 2027-01-15, and a day more
    assert said["held_when_it_began"]["lake"] == {"raw": {"objects": 2, "bytes": 10}}


def test_an_erasure_never_skips_a_store_that_is_not_set(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HORIZON_ENVIRONMENT", "local")
    monkeypatch.setattr(admin.ClickHouse, "from_settings", lambda _: None)
    assert admin.main(ERASE) == 2
    assert "HORIZON_CH_URL" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("command", "function"),
    [
        (["set-plan", "--tenant", str(TENANT), "--plan", "enterprise"], "_set_plan"),
        (["set-billing-terms", "--tenant", str(TENANT), "--first-month", "2027-01"], "_set_terms"),
        (["invoice-final", "--tenant", str(TENANT), "--last-month", "2027-01"], "_final_invoice"),
        (["billing-enroll", "--tenant", str(TENANT)], "_enroll"),
        (["projection-retention-enroll", "--tenant", str(TENANT)], "_enroll_retention"),
        (["projection-redrive", "--tenant", str(TENANT), "--run", str(CLOSING)], "_redrive"),
        (["outbox-redrive", "--tenant", str(TENANT)], "_redrive_outbox"),
        (["audit-enroll", "--tenant", str(TENANT)], "_enroll_audit"),
        (["members-sync-enroll", "--tenant", str(TENANT)], "_enroll_members_sync"),
    ],
)
def test_a_refusal_for_an_erased_tenant_is_told_and_exits_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], command: list[str], function: str
) -> None:
    """That each of these functions does refuse one is in tests/migrations/test_tenant_erasure_service.py."""

    async def refused(settings: Settings, *_: object) -> None:
        assert settings.pg_user == API
        raise tenancy.TenantErased("nothing is written for it")

    monkeypatch.setattr(admin, function, refused)
    assert admin.main(command) == 1
    assert "tenant_erased: nothing is written for it" in capsys.readouterr().err
