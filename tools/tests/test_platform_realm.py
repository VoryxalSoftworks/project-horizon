"""The platform admins' realm (infra/keycloak/horizon-platform-realm.json, ADR-0031) lets nobody in without a key."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
REALM: dict[str, Any] = json.loads(
    (ROOT / "infra/keycloak/horizon-platform-realm.json").read_text(encoding="utf-8")
)
FLOWS = {flow["alias"]: flow["authenticationExecutions"] for flow in REALM["authenticationFlows"]}


def steps(alias: str) -> list[tuple[str, str]]:
    return [
        (step["requirement"], step.get("authenticator") or step["flowAlias"])
        for step in FLOWS[alias]
    ]


def test_sign_in_requires_a_security_key() -> None:
    assert steps(REALM["browserFlow"]) == [
        ("ALTERNATIVE", "auth-cookie"),
        ("ALTERNATIVE", "platform browser forms"),
    ]
    assert steps("platform browser forms") == [
        ("REQUIRED", "auth-username-password-form"),
        ("REQUIRED", "webauthn-authenticator"),
    ]
    assert REALM["webAuthnPolicyUserVerificationRequirement"] == "required"


def test_no_client_takes_a_password_alone() -> None:
    assert steps(REALM["directGrantFlow"]) == [
        ("REQUIRED", "deny-access-authenticator")
    ]
    for client in REALM["clients"]:
        assert not client["directAccessGrantsEnabled"]
        assert not client["serviceAccountsEnabled"]
        assert not client["implicitFlowEnabled"]


def test_nobody_registers_or_resets_by_mail() -> None:
    assert REALM["registrationAllowed"] is False
    assert REALM["resetPasswordAllowed"] is False
    assert "identityProviders" not in REALM
    assert "smtpServer" not in REALM


def test_the_file_makes_no_user_and_holds_no_secret() -> None:
    assert "users" not in REALM
    assert "secret" not in json.dumps(REALM)


def test_tokens_live_as_short_as_the_customers() -> None:
    customers = json.loads(
        (ROOT / "infra/keycloak/horizon-realm.json").read_text(encoding="utf-8")
    )
    for name in (
        "accessTokenLifespan",
        "ssoSessionIdleTimeout",
        "ssoSessionMaxLifespan",
        "revokeRefreshToken",
    ):
        assert REALM[name] == customers[name]


def test_a_session_cannot_be_made_to_outlive_its_limits() -> None:
    """Without a list of its own, a client gets Keycloak's scopes, `offline_access` among them: a refresh token that
    no session limit ends."""
    (web,) = [c for c in REALM["clients"] if c["clientId"] == "horizon-console-web"]
    assert web["defaultClientScopes"] == ["basic", "acr", "roles", "web-origins"]
    assert web["optionalClientScopes"] == []
