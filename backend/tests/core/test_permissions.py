"""The permission matrix (08-multi-tenancy-and-security §3): the code, the architecture doc and the realm agree."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from horizon.core.permissions import (
    APPROVER,
    CONTRIBUTOR,
    MATRIX,
    ROLES,
    TENANT_ADMIN,
    VIEWER,
    Permission,
    permissions_for,
)

ROOT = Path(__file__).resolve().parents[3]
REALM = ROOT / "infra" / "keycloak" / "horizon-realm.json"
SECURITY = ROOT / "docs" / "01-architecture" / "08-multi-tenancy-and-security.md"
_CODE = re.compile(r"`([^`]+)`")


def documented_matrix() -> dict[str, frozenset[str]]:
    """The role table of 08 §3: the role's code in the first column, its permissions in the last."""
    text = SECURITY.read_text(encoding="utf-8")
    section = text[text.index("## 3. Authorization") : text.index("## 4. Tenant isolation")]
    rows = [line for line in section.splitlines() if line.startswith("| ") and "`" in line.split("|")[1]]
    matrix: dict[str, frozenset[str]] = {}
    for row in rows:
        cells = [cell.strip() for cell in row.strip("|").split("|")]
        matrix[_CODE.findall(cells[0])[0]] = frozenset(_CODE.findall(cells[-1]))
    return matrix


@pytest.mark.whole
def test_the_matrix_in_08_matches_the_code() -> None:
    assert documented_matrix() == {role: frozenset(map(str, granted)) for role, granted in MATRIX.items()}


@pytest.mark.whole
def test_every_realm_role_has_a_row() -> None:
    realm = json.loads(REALM.read_text(encoding="utf-8"))
    assert {role["name"] for role in realm["roles"]["client"]["horizon-api"]} == ROLES


@pytest.mark.whole
def test_every_permission_is_granted_by_some_role_but_the_one_of_provisioning_keys() -> None:
    assert set().union(*MATRIX.values()) == set(Permission) - {Permission.SCIM_PROVISION}


def test_permissions_for_unions_roles_and_ignores_unknown_ones() -> None:
    assert permissions_for([VIEWER]) == {Permission.DATA_READ}
    assert permissions_for([CONTRIBUTOR, APPROVER, "superuser"]) == MATRIX[CONTRIBUTOR] | MATRIX[APPROVER]
    assert permissions_for(["superuser"]) == frozenset()
    assert permissions_for([]) == frozenset()


def test_only_a_tenant_admin_manages_users_and_reads_the_audit_log() -> None:
    for permission in (Permission.USERS_MANAGE, Permission.AUDIT_READ):
        assert {role for role, granted in MATRIX.items() if permission in granted} == {TENANT_ADMIN}
