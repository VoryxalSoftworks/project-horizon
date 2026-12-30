"""The admin console holds no credential of another process (issue #114, ADR-0031), creating a tenant's above all."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import SecretStr

from horizon.core.db_roles import CONSOLE, OWNER, RUNTIME_ROLES
from horizon.core.settings import Settings, SettingsError, load_settings
from horizon_console.app import create_app

OTHERS = (
    "cache_url",
    "ch_admin_password",
    "ch_key",
    "ch_provisioner_password",
    "gateway_agent_ca_key",
    "grant_key",
    "keycloak_members_secret",
    "keycloak_provisioner_secret",
    "keycloak_supplier_accounts_secret",
    "local_key",
    "plan_key",
    "s3_access_key",
    "s3_secret_key",
    "smtp_password",
    "temporal_tls_cert",
    "temporal_tls_key",
    "tenant_key_policy",
)


def deployed(**held: Any) -> Settings:
    changes = {"environment": "production", "otlp_endpoint": None, **dict.fromkeys(OTHERS), **held}
    return load_settings(local_database_role=CONSOLE).model_copy(update=changes)


def test_a_deployed_console_starts_with_its_own_settings_only() -> None:
    create_app(deployed())


@pytest.mark.parametrize("name", OTHERS)
def test_the_console_refuses_to_start_with_a_credential_that_is_not_its_own(name: str) -> None:
    with pytest.raises(SettingsError, match=f"HORIZON_{name.upper()}"):
        create_app(deployed(**{name: SecretStr("synthetic")}))


@pytest.mark.parametrize("role", [*sorted({OWNER, *RUNTIME_ROLES} - {CONSOLE}), None])
def test_the_console_refuses_another_database_role(role: str | None) -> None:
    with pytest.raises(SettingsError, match="HORIZON_PG_USER is not that role"):
        create_app(deployed(pg_user=role))


def test_every_secret_setting_is_refused_or_the_consoles_own() -> None:
    """A secret added for another process joins the list above, or this test names it."""
    secret = {name for name, field in Settings.model_fields.items() if "SecretStr" in str(field.annotation)}
    assert secret - set(OTHERS) == {"pg_password"}


def test_the_platform_realm_is_never_the_customers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_PLATFORM_OIDC_ISSUER", "http://127.0.0.1:8080/realms/horizon/")

    with pytest.raises(SettingsError, match="a realm of its own"):
        load_settings()


@pytest.mark.parametrize("name", ["PLATFORM_OIDC_ISSUER", "PLATFORM_OIDC_JWKS_URL"])
def test_a_deployed_console_takes_signing_keys_over_tls_only(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setenv("HORIZON_ENVIRONMENT", "production")
    monkeypatch.setenv(f"HORIZON_{name}", "http://id.example.test/realms/horizon-platform")

    with pytest.raises(SettingsError, match=f"HORIZON_{name} must be https"):
        load_settings()
