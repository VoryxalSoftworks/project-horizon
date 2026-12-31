"""The operator commands that answer a data subject (issue #465), with no network: arguments, role, files, outcomes and
exit codes. What they change is in tests/migrations/test_data_subjects.py."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from uuid import UUID

import pytest

from horizon.core.db_roles import SUBJECT
from horizon.core.settings import Settings
from horizon.entrypoints import admin
from horizon.modules.tenancy import api as tenancy

USER = UUID("01937a2b-0000-7000-8000-000000000001")
TENANT = UUID("01937a2b-0000-7000-8000-000000000002")
WHO = ["--user", str(USER), "--reference", "DSR-1"]
EMAIL = "ana@example.test"


def test_an_export_goes_to_a_new_file_and_nothing_of_it_is_printed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    async def export(settings: Settings, user_id: UUID, reference: str, realm: str) -> tenancy.Export:
        assert (settings.pg_user, user_id, reference, realm) == (SUBJECT, USER, "DSR-1", "customers")
        return tenancy.Export({"user_id": USER, "account": {"email": EMAIL, "firstName": "Aná"}}, [TENANT])

    monkeypatch.setattr(admin, "_export_user", export)
    output = tmp_path / "export.json"
    assert admin.main(["user-export", *WHO, "--output", str(output)]) == 0
    content = output.read_bytes()
    assert json.loads(content) == {"user_id": str(USER), "account": {"email": EMAIL, "firstName": "Aná"}}
    printed = capsys.readouterr()
    assert hashlib.sha256(content).hexdigest() in printed.out and "audited in 1 tenant(s)" in printed.out
    assert EMAIL not in printed.out + printed.err

    assert admin.main(["user-export", *WHO, "--output", str(output)]) == 2  # never over a file that is there
    assert output.read_bytes() == content


def test_a_failed_export_leaves_no_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def export(*_: object) -> tenancy.Export:
        raise tenancy.UserNotFound("no such user")

    monkeypatch.setattr(admin, "_export_user", export)
    assert admin.main(["user-export", *WHO, "--output", str(tmp_path / "export.json")]) == 1
    assert list(tmp_path.iterdir()) == []


def test_a_correction_is_read_from_a_file_and_only_its_fields_are_named(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    async def correct(
        settings: Settings, user_id: UUID, reference: str, correction: tenancy.Correction, realm: str
    ) -> list[UUID]:
        assert (settings.pg_user, user_id, reference, realm) == (SUBJECT, USER, "DSR-1", "customers")
        assert (correction.email, correction.first_name, correction.last_name) == (EMAIL, "Ana", None)
        return [TENANT]

    monkeypatch.setattr(admin, "_correct_user", correct)
    changes = tmp_path / "changes.json"
    changes.write_text(json.dumps({"email": " Ana@Example.test", "first_name": "Ana"}), encoding="utf-8")
    assert admin.main(["user-correct", *WHO, "--changes", str(changes)]) == 0
    printed = capsys.readouterr()
    assert "corrected: email, first_name; audited in 1 tenant(s)" in printed.out
    assert EMAIL not in printed.out + printed.err


@pytest.mark.parametrize(
    ("content", "code"),
    [
        ("not json", 2),
        ("{}", 1),
        ("[]", 1),
        ('{"email": "no address"}', 1),
        ('{"first_name": ""}', 1),
        ('{"first_name": "A\\u0000"}', 1),
        ('{"last_name": 3}', 1),
        ('{"roles": "tenant-admin"}', 1),
    ],
)
def test_a_correction_that_is_not_one_changes_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path, content: str, code: int
) -> None:
    monkeypatch.setattr(admin, "_correct_user", None)  # calling it would fail the test
    changes = tmp_path / "changes.json"
    changes.write_text(content, encoding="utf-8")
    assert admin.main(["user-correct", *WHO, "--changes", str(changes)]) == code
    assert "no address" not in capsys.readouterr().err


def test_a_deletion_lists_what_is_kept_and_why(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    async def delete(
        settings: Settings, user_id: UUID, reference: str, email: str, *, leave_without_admin: bool, realm: str
    ) -> tenancy.Deletion:
        assert (settings.pg_user, user_id, reference, realm) == (SUBJECT, USER, "DSR-1", "customers")
        assert (email.strip(), leave_without_admin) == (EMAIL, True)
        return tenancy.Deletion([TENANT], deleted=4, cleared=1, without_admin=[TENANT])

    monkeypatch.setattr(admin, "_delete_user", delete)
    address = tmp_path / "email.txt"
    address.write_text(f"{EMAIL}\n", encoding="utf-8")
    assert admin.main(["user-delete", *WHO, "--email-file", str(address), "--leave-without-admin"]) == 0
    printed = capsys.readouterr()
    assert "account deleted, 4 row(s) deleted and 1 cleared" in printed.out
    for what, how_long, why in tenancy.kept_after_deletion():
        assert f"- {what}. {how_long}. {why}" in printed.out
    assert f"tenant {TENANT} has no tenant admin now" in printed.err
    assert EMAIL not in printed.out + printed.err


@pytest.mark.parametrize("error", [tenancy.AccountEmailMismatch("not theirs"), tenancy.LastTenantAdmin("the last")])
def test_a_refused_deletion_exits_1_with_its_reason(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path, error: tenancy.TenancyError
) -> None:
    async def delete(*_: object, **__: object) -> tenancy.Deletion:
        raise error

    monkeypatch.setattr(admin, "_delete_user", delete)
    address = tmp_path / "email.txt"
    address.write_text(EMAIL, encoding="utf-8")
    assert admin.main(["user-delete", *WHO, "--email-file", str(address)]) == 1
    assert f"{error.code}: {error}" in capsys.readouterr().err


def test_a_suppliers_person_is_corrected_in_their_own_realm_and_has_no_name(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    asked = []

    async def correct(*given: object) -> list[UUID]:
        asked.append(given[-1])
        return [TENANT]

    monkeypatch.setattr(admin, "_correct_user", correct)
    changes = tmp_path / "changes.json"
    of_a_supplier = ["user-correct", *WHO, "--realm", "suppliers", "--changes", str(changes)]
    changes.write_text(json.dumps({"email": EMAIL, "first_name": "Ana"}), encoding="utf-8")
    assert admin.main(of_a_supplier) == 2 and asked == []
    changes.write_text(json.dumps({"email": EMAIL}), encoding="utf-8")
    assert admin.main(of_a_supplier) == 0 and asked == ["suppliers"]
    assert EMAIL not in capsys.readouterr().out
