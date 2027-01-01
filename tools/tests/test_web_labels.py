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
from horizon.core.auditing import ACTION  # noqa: E402
from horizon.core.permissions import ROLES  # noqa: E402
from horizon.modules.ingestion.domain.uploads import BatchStatus, Rejection, UploadStatus  # noqa: E402
from horizon.modules.suppliers.domain.suppliers import CopyStatus, PersonState  # noqa: E402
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


def test_the_web_app_has_words_for_why_sso_failed() -> None:
    """What the settings of the company sign-in refuse, and how a change of them ends (issue #546)."""
    tenancy = "modules/tenancy"
    refused = re.findall(r'code = "(sso_\w+|invalid_sso_settings)"', source(f"{tenancy}/domain/errors.py"))
    ended = re.findall(r'NOT_(?:PROVEN|MADE) = "(\w+)"', source(f"{tenancy}/application/sso_changes.py"))
    assert {"sso_needs_local_admin", "sso_domain_taken"} <= set(refused) and ended, "the scan finds the codes"

    words = json.loads(CATALOGUE.read_text(encoding="utf-8")).keys()
    assert [c for c in {*refused, *ended} if not {f"admin.sso.error.{c}", f"admin.error.{c}"} & words] == []


def test_the_web_app_has_words_for_why_somebody_keeps_their_access() -> None:
    """What stops the end of the access of somebody whom the company's directory shut out (issue #592)."""
    stopped = re.findall(
        r"except (\w+) as error:\n(?: +#.*\n| +await self\.directory.*\n)* +await self\._refused\(",
        source("modules/tenancy/application/scim_access.py"),
    )
    errors = source("modules/tenancy/domain/errors.py")
    codes = dict(re.findall(r'^class (\w+)\(\w+\):.*?^    code = "(\w+)"', errors, re.MULTILINE | re.DOTALL))
    assert {"LastTenantAdmin", "ManagedMember"} <= set(stopped), "the scan finds what stops it"
    waiting = re.findall(r'^WAITING = "(\w+)"', source("modules/tenancy/domain/scim.py"), re.MULTILINE)
    assert len(waiting) == 1

    reasons = {codes[name] for name in stopped} | {*waiting, "other"}
    assert unlabelled({f"admin.directory.reason.{reason}" for reason in reasons}) == set()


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


def test_the_web_app_has_words_for_what_the_suppliers_screens_get() -> None:
    """The states of a person and of a copy, and why something was refused (issue #650)."""
    refused = set(re.findall(r'^    code = "(\w+)"', source("modules/suppliers/domain/errors.py"), re.MULTILINE))
    assert {"supplier_copy_outdated", "invalid_supplier_share"} <= refused, "the scan finds the codes"
    refused -= {"suppliers_error", "supplier_access_not_found"}  # the base of them, and the portal's own

    needed = {f"suppliers.error.{code}" for code in refused}
    needed |= {f"suppliers.people.state.{state.value}" for state in PersonState}
    needed |= {f"suppliers.copy.status.{status.value}" for status in CopyStatus}
    assert unlabelled(needed) == set()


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
    "members_sync_refused",  # the daily comparison, told by an alert, and the operator's command
    "tenant_not_found",
    "organization_conflict",
}
# Codes of a tenant's sign-in through its own provider (#37), which only the API's callers see: its screen brings them.
OF_SSO = {
    "invalid_sso_settings",
    "sso_domain_in_use",
    "sso_domain_limit",
    "sso_domain_not_found",
    "sso_domain_required",
    "sso_domain_taken",
    "sso_needs_local_admin",
    "sso_provider_fixed",
    "sso_secret_required",
    "sso_unavailable",
}
# Codes of support access (#551): its screen words the first two, and only the internal admin console gets the others.
OF_SUPPORT = {
    "support_access_not_found",
    "support_access_wrong_state",
    "support_access_exists",
    "support_reads_used",
    "support_view_not_covered",
}
# The line of the approval that names each view of the schema `support` (#595).
SUPPORT_LINES = {
    "forecast_runs": "runs",
    "data_loads": "loads",
    "data_quality": "loads",
    "plan_versions": "plans",
    "forecast_schedules": "schedules",
    "settings": "settings",
    "agents": "connections",
    "source_mappings": "connections",
    "source_mapping_versions": "connections",
    "webhooks": "webhooks",
    "webhook_deliveries": "webhooks",
    "run_numbers": "numbers",
    "plan_numbers": "numbers",
}
# Codes of SCIM (#134), which only a company's directory gets.
OF_SCIM = {"scim_busy", "scim_invalid", "scim_user_exists", "scim_user_not_found"} | {
    "scim_group_exists",
    "scim_group_not_found",
}
# Codes only the internal admin console answers, whose app has its own words (ADR-0031).
OF_CONSOLE = {"tenant_request_not_found", "tenant_request_open", "tenant_requests_full"}
# Codes only operator commands answer, on a terminal: tenant-close and tenant-reopen (ADR-0026), user-export,
# user-correct and user-delete (ADR-0027), tenant-erase and the commands that refuse an erased tenant (ADR-0028). The
# console answers `tenant_not_active` too, to who asks for support access. The test checks that no route and no workflow reaches the services that raise them.
OF_OPERATORS = {
    "account_email_mismatch",
    "address_taken",
    "closing_changed",
    "erasure_refused",
    "invalid_correction",
    "invalid_reference",
    "tenant_erased",
    "tenant_not_active",
    "tenant_not_closed",
    "tenant_slug_mismatch",
}


def test_the_web_app_has_words_for_why_a_member_change_failed() -> None:
    """What the tenancy module refuses, and how its worker ends a change it could not make."""
    tenancy = "modules/tenancy"
    refusals = set(re.findall(r'^    code = "(\w+)"', source(f"{tenancy}/domain/errors.py"), re.MULTILINE))
    lost = re.findall(r'^CHANGE_LOST = "(\w+)"', source(f"{tenancy}/domain/members.py"), re.MULTILINE)
    not_made = re.findall(r'^NOT_MADE = "(\w+)"', source(f"{tenancy}/workflows/member_activities.py"), re.MULTILINE)
    assert "last_tenant_admin" in refusals and lost and not_made, "the scan finds every code"
    assert NOT_OF_MEMBERS | OF_OPERATORS | OF_SSO | OF_SCIM | OF_CONSOLE | OF_SUPPORT <= refusals
    reached = [path for part in ("http", "workflows") for path in (BACKEND / tenancy / part).rglob("*.py")]
    closing = re.compile(
        r"\b(?:closing|data_subjects|erasure|refuse_erased)\b"
        r"|\b(?:close|reopen|erase)_tenant\b|\b(?:export|correct|delete)_user\b"
    )
    assert reached and not [path.name for path in reached if closing.search(path.read_text(encoding="utf-8"))]

    elsewhere = NOT_OF_MEMBERS | OF_OPERATORS | OF_SSO | OF_SCIM | OF_CONSOLE | OF_SUPPORT
    needed = {f"admin.error.{code}" for code in (refusals - elsewhere) | {*lost, *not_made}}
    assert unlabelled(needed) == set()


def test_the_approval_of_a_support_access_names_all_that_it_opens() -> None:
    """The web app sends the version of the list that it shows: it has a line for each view of that version, and says
    what an access of each version covers."""
    tree = ast.parse(source("modules/tenancy/domain/support_access.py"))
    values = {
        node.targets[0].id: ast.literal_eval(node.value)
        for node in tree.body
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id in ("LIST_VERSION", "SINCE")
    }
    screen = (ROOT / "apps/web/src/features/admin/support/api.ts").read_text(encoding="utf-8")
    shown = re.search(r"^export const SEES = \{\n((?:  \w+: \d+,\n)+)\}", screen, re.MULTILINE)
    sent = re.search(r"^export const LIST_VERSION = (\d+);", screen, re.MULTILINE)
    assert shown and sent
    lines = {name: int(since) for name, since in re.findall(r"(\w+): (\d+)", shown[1])}

    assert int(sent[1]) == values["LIST_VERSION"] == max(values["SINCE"].values()) == max(lines.values())
    assert {view: lines.get(SUPPORT_LINES.get(view, "")) for view in values["SINCE"]} == values["SINCE"]
    needed = {f"admin.support.sees.{line}" for line in lines}
    needed |= {f"admin.support.covers.{version}" for version in range(1, values["LIST_VERSION"] + 1)}
    assert unlabelled(needed) == set()


# What the notice of a request calls each line of the approval, in the app's languages. A mail has the first two.
SUPPORT_NOTICE = {
    "runs": ("previsões", "forecasts", "pronósticos"),
    "loads": ("cargas de dados", "data loads", "cargas de datos"),
    "plans": ("planos", "plans", "planes"),
    "schedules": ("agendamentos", "schedules", "programación"),
    "settings": ("configurações", "settings", "configuración"),
    "connections": ("conexões", "connections", "conexiones"),
    "numbers": ("os números das previsões e dos planos", "the numbers of forecasts and plans", "los números de los pronósticos y de los planes"),
    "webhooks": ("conexões", "connections", "conexiones"),
}


def test_the_notice_of_a_support_request_names_what_the_approval_opens() -> None:
    from horizon.modules.notifications.domain.notices import NoticeKind
    from horizon.modules.notifications.domain.templates import TEMPLATES

    assert SUPPORT_NOTICE.keys() == set(SUPPORT_LINES.values())
    mails = TEMPLATES[NoticeKind.SUPPORT_REQUESTED]
    for place, language in enumerate(("pt-BR", "en", "es-419")):
        catalogue = json.loads(CATALOGUE.with_name(f"{language}.json").read_text(encoding="utf-8"))
        texts = [catalogue["notifications.kind.support_requested"]]
        if language in mails:
            texts.append(mails[language].body)
        for text in texts:
            assert [words for words in SUPPORT_NOTICE.values() if words[place] not in text] == []


def recorded_actions() -> set[str]:
    """Every action that the code of the backend's services names: in the mark of a route or an activity, or in what records an event."""
    found = set()
    for file in BACKEND.parent.rglob("*.py"):
        if "tests" in file.parts:
            continue
        for call in ast.walk(ast.parse(file.read_text(encoding="utf-8"))):
            if not isinstance(call, ast.Call):
                continue
            name = call.func.id if isinstance(call.func, ast.Name) else getattr(call.func, "attr", "")
            if name in ("audited", "record"):
                texts = (
                    one.value for argument in call.args for one in ast.walk(argument) if isinstance(one, ast.Constant)
                )
                found |= {text for text in texts if isinstance(text, str) and ACTION.fullmatch(text)}
    return found


def test_the_audit_log_screen_has_words_for_every_action_and_kind_of_actor() -> None:
    """And for no other: its filter offers the actions it has words for (issue #86)."""
    actions = recorded_actions()
    assert {"upload.requested", "tenant.created", "plan_version.frozen"} <= actions, "marks and records are both found"
    catalogue = json.loads(CATALOGUE.read_text(encoding="utf-8"))
    assert {key.removeprefix("admin.action.") for key in catalogue if key.startswith("admin.action.")} == actions

    kinds = re.search(
        r"^class ActorType\(StrEnum\):\n((?:    .*\n)+)", source("modules/audit/domain/event.py"), re.MULTILINE
    )
    assert kinds
    assert unlabelled({f"admin.actor.{kind}" for kind in re.findall(r'= "(\w+)"', kinds[1])}) == set()


# Reasons of a failed run that only support can use: the web app shows the general text and the run's id for them.
FOR_SUPPORT = {"run_inputs_changed", "run_outputs_invalid", "model_weights_unavailable", "run_failed"}


def test_the_web_app_has_words_for_why_a_forecast_run_failed() -> None:
    """For each reason that is not for support alone: a new one is given words, or is put there (issue #434)."""
    domain = "modules/forecasting/domain"
    raised = dict(re.findall(r'^class (\w+)\(ForecastingError\):\n(?:    .*\n|\n)*?    code = "(\w+)"',
                             source(f"{domain}/errors.py") + source(f"{domain}/runs.py"), re.MULTILINE))
    body = re.search(r"^class RunFailure\(StrEnum\):\n((?:    .*\n|\n)+)", source(f"{domain}/runs.py"), re.MULTILINE)
    assert body
    reasons = {raised[name] for name in re.findall(r"^    [A-Z_]+ = (\w+)\.code", body[1], re.MULTILINE)}
    reasons |= set(re.findall(r'^    [A-Z_]+ = "(\w+)"', body[1], re.MULTILINE))
    assert {"history_too_short", "run_lost"} <= reasons and FOR_SUPPORT <= reasons
    assert unlabelled({f"forecast.reason.{code}" for code in reasons - FOR_SUPPORT}) == set()


def test_the_web_app_has_words_for_why_an_item_location_has_no_levels() -> None:
    """The reasons that the levels of a run give, and the one of stock that no run has (issue #112)."""
    computed = re.search(r'^NO_FORECAST, .* = (".*")$', source("ml/safety_stock.py"), re.MULTILINE)
    health = source("modules/forecasting/domain/inventory_health.py")
    absent = re.search(r'^NOT_IN_RUN = "(\w+)"', health, re.MULTILINE)
    assert computed and absent, "where the reasons are named"
    reasons = {absent[1], *re.findall(r'"(\w+)"', computed[1])}
    assert "no_lead_time" in reasons
    assert unlabelled({f"inventory.reason.{reason}" for reason in reasons}) == set()
