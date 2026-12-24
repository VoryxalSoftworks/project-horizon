"""The web app has words for every dataset, column, allowed value, status, refusal, quality rule and part of the
readiness score the ingestion API can name (issues #21 and #394). Its own tests check that its three catalogues have
the same messages, so one is enough here. The `workbot` job has no backend environment: what this imports of the backend
is standard library only, and the names in modules that need more are read from their source."""

from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend/src"))

from horizon.core.canonical.contracts import CONTRACTS  # noqa: E402
from horizon.core.permissions import ROLES  # noqa: E402
from horizon.modules.ingestion.domain.uploads import BatchStatus, Rejection, UploadStatus  # noqa: E402
from horizon.modules.tenancy.domain.members import MemberState  # noqa: E402

BACKEND = ROOT / "backend/src/horizon"
CATALOGUE = ROOT / "apps/web/src/i18n/en.json"
UNLABELLED = {("locations", "state")}  # its values are the states' own codes
QUALITY = ("core/canonical/validation.py", "modules/ingestion/domain/quality.py")  # where the rules are named
RULE = re.compile(r'(?:found\.\w+\(|_add\(findings,|Finding\()\s*"(\w+)"')


def source(file: str) -> str:
    return (BACKEND / file).read_text(encoding="utf-8")


def unlabelled(needed: set[str]) -> set[str]:
    return needed - json.loads(CATALOGUE.read_text(encoding="utf-8")).keys()


def readiness_parts() -> set[str]:
    found = re.search(r"^WEIGHTS = (\{[^}]*\})", source("modules/ingestion/domain/readiness.py"), re.MULTILINE)
    assert found, "WEIGHTS in readiness.py names the parts of the score"
    return set(ast.literal_eval(found[1]))


def test_the_web_app_has_words_for_what_ingestion_names() -> None:
    needed = {f"data.dataset.{name}" for name in CONTRACTS}
    for contract in CONTRACTS.values():
        for column in contract.columns:
            needed.add(f"data.column.{column.name}")
            if (contract.name, column.name) not in UNLABELLED:
                needed |= {f"data.value.{value}" for value in column.allowed}
    needed |= {f"data.status.{status.value}" for status in (*UploadStatus, *BatchStatus)}
    needed |= {f"data.rejection.{reason.value}" for reason in Rejection}

    rules = {rule for file in QUALITY for rule in RULE.findall(source(file))}
    assert {"empty_text", "gaps", "future_period", "duplicate_key"} <= rules, "the scan finds every way to name a rule"
    needed |= {f"data.rule.{rule}" for rule in rules}
    needed |= {f"data.readiness.part.{part}" for part in readiness_parts()}

    assert unlabelled(needed) == set()


def test_the_web_app_has_words_for_roles_and_member_states() -> None:
    """Each role also says what it lets a member do, since the members screen gives them (issue #413)."""
    needed = {f"admin.role.{role}{what}" for role in ROLES for what in ("", ".about")}

    assert unlabelled(needed | {f"admin.state.{state.value}" for state in MemberState}) == set()


# Codes of the tenancy module that the members screen never gets, or that it words as another (features/admin/messages.ts).
NOT_OF_MEMBERS = {
    "tenancy_error",
    "invalid_slug",
    "invalid_tenant_name",
    "tenant_slug_taken",
    "flag_not_found",
    "flag_not_tenant_choice",
    "federated_user",
    "member_change_not_found",
    "tenant_not_found",
    "organization_conflict",
}


def test_the_web_app_has_words_for_why_a_member_change_failed() -> None:
    """What the tenancy module refuses, and how its worker ends a change it could not make."""
    tenancy = "modules/tenancy"
    refusals = set(re.findall(r'^    code = "(\w+)"', source(f"{tenancy}/domain/errors.py"), re.MULTILINE))
    lost = re.findall(r'^CHANGE_LOST = "(\w+)"', source(f"{tenancy}/domain/members.py"), re.MULTILINE)
    not_made = re.findall(r'^NOT_MADE = "(\w+)"', source(f"{tenancy}/workflows/member_activities.py"), re.MULTILINE)
    assert "last_tenant_admin" in refusals and lost and not_made, "the scan finds every code"
    assert NOT_OF_MEMBERS <= refusals

    needed = {f"admin.error.{code}" for code in (refusals - NOT_OF_MEMBERS) | {*lost, *not_made}}
    assert unlabelled(needed) == set()
