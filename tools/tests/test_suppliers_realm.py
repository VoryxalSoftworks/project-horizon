"""The realm of suppliers' people (infra/keycloak/horizon-suppliers-realm.json, ADR-0036): accounts by invitation only,
a second factor for everybody, and one client that reaches this realm's users and nothing else."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
REALM: dict[str, Any] = json.loads(
    (ROOT / "infra/keycloak/horizon-suppliers-realm.json").read_text(encoding="utf-8")
)
CUSTOMERS: dict[str, Any] = json.loads(
    (ROOT / "infra/keycloak/horizon-realm.json").read_text(encoding="utf-8")
)
CLIENTS = {client["clientId"]: client for client in REALM["clients"]}


def flow(realm: dict[str, Any], alias: str) -> list[object]:
    """The flow's steps, those of its subflows inside."""
    found = next(
        each for each in realm["authenticationFlows"] if each["alias"] == alias
    )
    return [
        (
            step["requirement"],
            step.get("authenticator") or flow(realm, step["flowAlias"]),
        )
        for step in found["authenticationExecutions"]
    ]


def names(steps: list[object]) -> set[str]:
    found = set()
    for _, step in steps:  # type: ignore[misc]
        found |= names(step) if isinstance(step, list) else {step}
    return found


def test_nobody_makes_an_account_by_themself() -> None:
    assert REALM["registrationAllowed"] is False
    assert REALM["organizationsEnabled"] is False
    assert "identityProviders" not in REALM


def test_everybody_signs_in_with_a_second_factor() -> None:
    used = names(flow(REALM, REALM["browserFlow"]))
    assert {
        "auth-username-password-form",
        "auth-otp-form",
        "webauthn-authenticator",
    } <= used
    assert "identity-provider-redirector" not in used
    # No other way than a session that is open already, and in it no step that can be left out.
    cookie, (needed, forms) = flow(REALM, REALM["browserFlow"])  # type: ignore[misc]
    assert (cookie, needed) == (("ALTERNATIVE", "auth-cookie"), "ALTERNATIVE")
    assert [need for need, _ in forms] == ["REQUIRED", "REQUIRED"]
    _, (_, second) = forms
    assert second == flow(CUSTOMERS, "horizon second factor")
    _, (_, code) = second
    assert code[-1] == ("REQUIRED", "auth-otp-form")


def test_a_password_is_as_strong_and_a_session_as_short_as_the_customers() -> None:
    for name in (
        *("accessTokenLifespan", "ssoSessionIdleTimeout", "ssoSessionMaxLifespan"),
        *(
            "revokeRefreshToken",
            "refreshTokenMaxReuse",
            "passwordPolicy",
            "verifyEmail",
        ),
        *("bruteForceProtected", "failureFactor", "otpPolicyLookAheadWindow"),
    ):
        assert REALM[name] == CUSTOMERS[name], name


def test_no_client_takes_a_password_alone() -> None:
    for client in CLIENTS.values():
        assert not client["directAccessGrantsEnabled"]
        assert not client["implicitFlowEnabled"]
        assert not client.get("fullScopeAllowed", False)


def test_a_session_cannot_be_made_to_outlive_its_limits() -> None:
    web = CLIENTS["horizon-portal-web"]
    assert web["optionalClientScopes"] == []
    assert "offline_access" not in web["defaultClientScopes"]
    assert web["attributes"]["pkce.code.challenge.method"] == "S256"


def test_one_service_manages_accounts_and_nothing_else() -> None:
    services = [name for name, one in CLIENTS.items() if one["serviceAccountsEnabled"]]
    assert services == ["horizon-supplier-accounts"]
    [account] = REALM["users"]
    assert account["serviceAccountClientId"] == "horizon-supplier-accounts"
    assert account["clientRoles"] == {"realm-management": ["manage-users"]}


def test_the_file_holds_no_secret_and_nobody() -> None:
    assert len(REALM["users"]) == 1 and "credentials" not in REALM["users"][0]
    assert not [name for name, one in CLIENTS.items() if "secret" in one]
