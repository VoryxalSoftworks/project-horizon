"""The provisioner's process (issue #550, ADR-0031): the credentials it takes, and that no other process takes them. Its
work is in tests/migrations/test_tenant_requests.py."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from pydantic import SecretStr

from horizon.core.db_roles import API, PROVISIONER, WORKER
from horizon.core.settings import Settings, SettingsError, load_settings
from horizon.entrypoints import provisioner, scheduler, worker
from horizon.entrypoints.api import create_app as create_api
from horizon_console.app import create_app as create_console
from horizon_gateway.app import create_app as create_gateway

OWN = {
    "HORIZON_ENVIRONMENT": "production",
    "HORIZON_PG_HOST": "db.example.test",
    "HORIZON_PG_USER": PROVISIONER,
    "HORIZON_PG_PASSWORD": "synthetic",
    "HORIZON_OIDC_ISSUER": "https://id.example.test/realms/horizon",
    "HORIZON_KEYCLOAK_PROVISIONER_SECRET": "synthetic",
    "HORIZON_KEY_SERVICE": "aws-kms",
    "HORIZON_TENANT_KEY_PATTERN": "alias/horizon-production-tenant-{tenant_id}",
    "HORIZON_TENANT_KEY_POLICY": '{"Statement": [], "For": "{tenant_id}"}',
    "HORIZON_CH_URL": "https://clickhouse.example.test:8443",
    "HORIZON_CH_KEY": "alias/horizon-production-clickhouse",
    "HORIZON_CH_PROVISIONER_PASSWORD": "synthetic",
}
OTHERS = {
    "cache_url": "redis://cache.example.test:6379/0",
    "ch_admin_user": "admin",
    "ch_admin_password": "synthetic",
    "gateway_agent_ca_key": "synthetic",
    "grant_key": "alias/horizon-production-tenant-grants",
    "keycloak_members_secret": "synthetic",
    "local_key": "c3ludGhldGljLXN5bnRoZXRpYy1zeW50aGV0aWMhISE=",
    "plan_key": "alias/horizon-production-agent-plans",
    "s3_access_key": "synthetic",
    "s3_secret_key": "synthetic",
    "smtp_password": "synthetic",
    "temporal_tls_cert": "synthetic",
    "temporal_tls_key": "synthetic",
}
NEEDS = {  # settings that make no sense alone
    "gateway_agent_ca_key": {"HORIZON_GATEWAY_AGENT_CA": "synthetic"},
    "smtp_password": {"HORIZON_SMTP_USER": "horizon"},
    "temporal_tls_cert": {"HORIZON_TEMPORAL_TLS_KEY": "synthetic"},
    "temporal_tls_key": {"HORIZON_TEMPORAL_TLS_CERT": "synthetic"},
}

Load = Callable[..., Settings]


@pytest.fixture
def deployed(monkeypatch: pytest.MonkeyPatch) -> Load:
    def load(without: str = "", **more: str) -> Settings:
        for name, value in {**OWN, **more}.items():
            monkeypatch.setenv(name, value)
        if without:
            monkeypatch.delenv(without)
        return load_settings()

    return load


def test_its_own_secret_is_enough(deployed: Load) -> None:
    provisioner.check_credentials(deployed())


@pytest.mark.parametrize("name", OTHERS)
def test_it_refuses_each_credential_of_another_process(
    deployed: Load, name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = deployed(**{f"HORIZON_{name.upper()}": OTHERS[name], **NEEDS.get(name, {})})

    with pytest.raises(SettingsError, match=f"HORIZON_{name.upper()}") as refused:
        provisioner.check_credentials(settings)

    assert "synthetic" not in str(refused.value)
    assert provisioner.main() == 2  # and the process ends with it, before it connects to anything
    assert str(refused.value) in capsys.readouterr().err


def test_every_secret_setting_is_refused_or_its_own() -> None:
    """A secret added for another process joins the list above, or this test names it."""
    secret = {name for name, field in Settings.model_fields.items() if "SecretStr" in str(field.annotation)}
    assert secret - set(OTHERS) == {"pg_password", "keycloak_provisioner_secret", "ch_provisioner_password"}


@pytest.mark.parametrize(
    "name",
    [
        "HORIZON_OIDC_ISSUER",
        "HORIZON_KEYCLOAK_PROVISIONER_SECRET",
        "HORIZON_TENANT_KEY_PATTERN",
        "HORIZON_TENANT_KEY_POLICY",
        "HORIZON_CH_URL",
        "HORIZON_CH_PROVISIONER_PASSWORD",
    ],
)
def test_it_does_not_start_without_one_of_its_own(deployed: Load, name: str) -> None:
    with pytest.raises(SettingsError, match=name):
        provisioner.check_credentials(deployed(without=name))


@pytest.mark.parametrize("role", [API, WORKER, "horizon"])
def test_it_connects_as_its_own_database_role_only(deployed: Load, role: str) -> None:
    with pytest.raises(SettingsError, match="HORIZON_PG_USER"):
        provisioner.check_credentials(deployed(HORIZON_PG_USER=role))


def test_sandbox_may_lack_the_key_service_and_clickhouse(deployed: Load, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in OWN:
        if name.startswith(("HORIZON_CH_", "HORIZON_KEY_S", "HORIZON_TENANT")):
            monkeypatch.delenv(name, raising=False)
    kept = {name: value for name, value in OWN.items() if not name.startswith(("HORIZON_CH", "HORIZON_KEY_S"))}
    kept = {name: value for name, value in kept.items() if not name.startswith("HORIZON_TENANT")}
    for name, value in {**kept, "HORIZON_ENVIRONMENT": "sandbox"}.items():
        monkeypatch.setenv(name, value)

    provisioner.check_credentials(load_settings())


def _process(name: str) -> Callable[[Settings], Any]:
    if name in worker.REGISTRY or name in worker.LAZY_REGISTRY:
        return lambda settings: worker.refuse_other_credentials(settings, name)
    return {
        "api": create_api,
        "console": create_console,
        "gateway": create_gateway,
        "scheduler": scheduler.refuse_other_credentials,
    }[name]


@pytest.mark.parametrize("credential", ["keycloak_provisioner_secret", "ch_provisioner_password", "tenant_key_policy"])
@pytest.mark.parametrize("process", ["api", "console", "gateway", "scheduler", *worker.REGISTRY, *worker.LAZY_REGISTRY])
def test_every_other_process_refuses_the_provisioners(process: str, credential: str) -> None:
    # Deployed, with none of the secrets that a process may refuse first.
    names = {name for name, field in Settings.model_fields.items() if "SecretStr" in str(field.annotation)}
    bare = {**dict.fromkeys(names), "ch_admin_user": None, "environment": "production", "otlp_endpoint": None}
    held = "synthetic" if credential == "tenant_key_policy" else SecretStr("synthetic")
    settings = load_settings().model_copy(update={**bare, credential: held})

    with pytest.raises(SettingsError, match=f"HORIZON_{credential.upper()}"):
        _process(process)(settings)
