"""The operator command `set-member-roles` (issue #12), with no network: arguments, outcomes and exit codes. What it
changes in Keycloak and the audit log is in tests/migrations/test_member_roles.py."""

from __future__ import annotations

from uuid import UUID

import pytest

from horizon.core.settings import Settings
from horizon.entrypoints import admin
from horizon.modules.tenancy import api as tenancy

USER = UUID("01937a2b-0000-7000-8000-0000000000aa")
TENANT = UUID("01937a2b-0000-7000-8000-000000000001")
COMMAND = ["set-member-roles", "--tenant", str(TENANT), "--user", str(USER)]


@pytest.mark.parametrize(("changed", "said"), [(True, "roles changed"), (False, "already held")])
def test_it_gives_the_roles_named_and_says_whether_they_changed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], changed: bool, said: str
) -> None:
    async def change(settings: Settings, tenant_id: UUID, user_id: UUID, roles: frozenset[str]) -> bool:
        assert (tenant_id, user_id, roles) == (TENANT, USER, {"viewer", "approver"})
        return changed

    monkeypatch.setattr(admin, "_set_member_roles", change)
    assert admin.main([*COMMAND, "--role", "viewer", "--role", "approver"]) == 0
    assert said in capsys.readouterr().out


def test_it_changes_roles_as_the_members_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """The provisioner may not map a role of the API (#307)."""
    seen: list[object] = []

    async def change(*_: object, directory: object, **__: object) -> bool:
        seen.append(directory)
        return True

    members_client = object()
    monkeypatch.setattr(tenancy.KeycloakOrganizations, "for_members", lambda *_: members_client)
    monkeypatch.setattr(tenancy, "set_member_roles", change)
    assert admin.main([*COMMAND, "--role", "viewer"]) == 0
    assert seen == [members_client]


@pytest.mark.parametrize("error", [tenancy.MemberNotFound("not here"), tenancy.RolesShared("several")])
def test_a_refused_change_exits_1_with_its_reason(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], error: tenancy.TenancyError
) -> None:
    async def change(*_: object) -> bool:
        raise error

    monkeypatch.setattr(admin, "_set_member_roles", change)
    assert admin.main([*COMMAND, "--role", "viewer"]) == 1
    assert f"{error.code}: {error}" in capsys.readouterr().err


@pytest.mark.parametrize("roles", [[], ["--role", "superuser"]], ids=["no role", "an unknown role"])
def test_a_bad_role_changes_nothing(monkeypatch: pytest.MonkeyPatch, roles: list[str]) -> None:
    async def never(*_: object) -> bool:
        raise AssertionError("not called")

    monkeypatch.setattr(admin, "_set_member_roles", never)
    with pytest.raises(SystemExit) as exited:
        admin.main([*COMMAND, *roles])
    assert exited.value.code == 2
