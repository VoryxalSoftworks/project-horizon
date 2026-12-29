import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from horizon.core.settings import (
    LOCAL_ENVIRONMENTS,
    Settings,
    SettingsError,
    load_settings,
    refuse_job_credentials,
)


def test_settings_read_horizon_variables(deployed: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_PG_HOST", "db.internal")
    monkeypatch.setenv("HORIZON_PG_PORT", "6432")
    monkeypatch.setenv("HORIZON_PG_USER", "api_rt")
    monkeypatch.setenv("HORIZON_PG_PASSWORD", "from-secret-store")
    monkeypatch.setenv("HORIZON_CACHE_URL", "redis://cache.internal:6379/0")
    monkeypatch.setenv("HORIZON_S3_BUCKET", "horizon-staging-lake")
    monkeypatch.setenv("HORIZON_READINESS_TIMEOUT_SECONDS", "1.5")

    settings = load_settings()

    assert settings.environment == "staging"
    assert settings.pg_host == "db.internal"
    assert settings.pg_port == 6432
    assert settings.pg_password.get_secret_value() == "from-secret-store"
    assert settings.s3_bucket == "horizon-staging-lake"
    assert settings.s3_access_key is None  # deployed roles use their workload identity
    assert settings.readiness_timeout_seconds == 1.5


def test_local_defaults_match_the_local_stack() -> None:
    settings = load_settings()

    assert settings.environment == "local"
    assert (settings.pg_host, settings.pg_port, settings.pg_database) == ("127.0.0.1", 5432, "horizon")
    assert settings.s3_endpoint == "http://127.0.0.1:9900"
    assert settings.cache_url.get_secret_value() == "redis://127.0.0.1:6379/0"


def test_secrets_are_not_shown_in_repr() -> None:
    assert "horizon-local" not in repr(load_settings())


@pytest.mark.parametrize(
    ("name", "value"),
    [("HORIZON_PG_PORT", "not-a-port"), ("HORIZON_PG_PORT", "70000"), ("HORIZON_ENVIRONMENT", "qa")],
)
def test_invalid_setting_is_rejected_by_name(monkeypatch: pytest.MonkeyPatch, name: str, value: str) -> None:
    monkeypatch.setenv(name, value)

    with pytest.raises(SettingsError) as error:
        load_settings()

    assert name in str(error.value)
    assert value not in str(error.value)


def test_deployed_environment_starts_without_connection_settings(deployed: None) -> None:
    # Until infra sets them, a deployed role starts and /readyz reports the dependency as not_configured.

    settings = load_settings()

    assert not (settings.database_configured or settings.cache_configured or settings.object_storage_configured)
    assert settings.pg_host is None and settings.s3_access_key is None and settings.s3_endpoint is None


def test_partial_database_settings_are_rejected(deployed: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_ENVIRONMENT", "production")
    monkeypatch.setenv("HORIZON_PG_HOST", "db.internal")

    with pytest.raises(SettingsError) as error:
        load_settings()

    assert "HORIZON_PG_USER" in str(error.value)
    assert "HORIZON_PG_PASSWORD" in str(error.value)
    assert "db.internal" not in str(error.value)


def test_preview_counts_as_a_local_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_ENVIRONMENT", "preview")

    settings = load_settings()

    assert settings.is_local
    assert settings.pg_host == "127.0.0.1"
    assert settings.database_configured and settings.cache_configured and settings.object_storage_configured


@pytest.mark.parametrize(
    ("environment", "expected"),
    [("local", "http://127.0.0.1:4318"), ("ci", None), ("preview", None), ("staging", None)],
)
def test_otlp_endpoint_local_default_only(
    monkeypatch: pytest.MonkeyPatch, environment: str, expected: str | None
) -> None:
    """Only `local` runs the lgtm container; elsewhere nothing is exported until infra sets the endpoint."""
    monkeypatch.setenv("HORIZON_ENVIRONMENT", environment)

    assert Settings().otlp_endpoint == expected


def test_otlp_endpoint_is_read_and_empty_turns_export_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_OTLP_ENDPOINT", "http://otel-collector.observability:4318")
    assert load_settings().otlp_endpoint == "http://otel-collector.observability:4318"

    monkeypatch.setenv("HORIZON_OTLP_ENDPOINT", "")
    assert load_settings().otlp_endpoint is None


def test_otlp_endpoint_must_be_an_http_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_OTLP_ENDPOINT", "otel-collector:4317")

    with pytest.raises(SettingsError, match="HORIZON_OTLP_ENDPOINT"):
        load_settings()


@pytest.mark.slow
def test_invalid_setting_fails_startup_without_echoing_secrets() -> None:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("HORIZON_")}
    env |= {"HORIZON_PG_PASSWORD": "s3cr3t-value", "HORIZON_PG_PORT": "s3cr3t-port"}

    proc = subprocess.run(
        [sys.executable, "-c", "import horizon.entrypoints.api"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert proc.returncode != 0
    assert "HORIZON_PG_PORT" in proc.stderr
    assert "s3cr3t" not in proc.stderr + proc.stdout


def test_settings_are_immutable() -> None:
    settings: Settings = load_settings()

    with pytest.raises(ValueError):
        settings.pg_host = "elsewhere"  # type: ignore[misc]


# --- Secrets from mounted files (External Secrets → Kubernetes Secret → volume) ---


def test_settings_read_a_mounted_secret_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "HORIZON_PG_PASSWORD").write_text("from-a-file\n", encoding="utf-8")
    monkeypatch.setenv("HORIZON_SECRETS_DIR", str(tmp_path))

    settings = load_settings()

    assert settings.pg_password is not None
    assert settings.pg_password.get_secret_value() == "from-a-file"


def test_an_environment_variable_wins_over_a_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "HORIZON_PG_PASSWORD").write_text("from-a-file", encoding="utf-8")
    monkeypatch.setenv("HORIZON_SECRETS_DIR", str(tmp_path))
    monkeypatch.setenv("HORIZON_PG_PASSWORD", "from-the-environment")

    settings = load_settings()

    assert settings.pg_password is not None
    assert settings.pg_password.get_secret_value() == "from-the-environment"


def test_a_missing_secrets_directory_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_SECRETS_DIR", str(tmp_path / "not-mounted"))

    with pytest.raises(SettingsError, match="HORIZON_SECRETS_DIR"):
        load_settings()


def test_a_bad_secret_file_is_named_without_its_value(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "HORIZON_PG_PORT").write_text("s3cr3t-port", encoding="utf-8")
    monkeypatch.setenv("HORIZON_SECRETS_DIR", str(tmp_path))

    with pytest.raises(SettingsError) as error:
        load_settings()

    assert "HORIZON_PG_PORT" in str(error.value)
    assert "s3cr3t" not in str(error.value)


# --- Workload limits (13-hosting-substrates-and-sandbox §5.3) ---

LIMIT_NAMES = ("series_per_run", "run_concurrency", "tenants", "upload_mb")


def test_limits_have_local_defaults() -> None:
    limits = load_settings().limits

    assert all(getattr(limits, name) > 0 for name in LIMIT_NAMES)


def test_limits_are_read_from_the_environment(deployed: None) -> None:
    limits = load_settings().limits

    assert (limits.series_per_run, limits.run_concurrency, limits.tenants, limits.upload_mb) == (5000, 1, 10, 50)


@pytest.mark.parametrize("missing", [f"HORIZON_LIMITS_{name.upper()}" for name in LIMIT_NAMES])
def test_a_deployed_environment_without_a_limit_fails_closed(
    deployed: None, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    monkeypatch.delenv(missing)
    settings = load_settings()  # roles that enforce no cap, such as the migration job, still start

    with pytest.raises(SettingsError, match=missing):
        settings.limits  # noqa: B018 - reading them is the check


@pytest.mark.parametrize("missing", [f"HORIZON_LIMITS_{name.upper()}" for name in LIMIT_NAMES])
def test_the_api_refuses_to_start_without_a_limit(
    deployed: None, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    from horizon.entrypoints.api import create_app

    monkeypatch.delenv(missing)

    with pytest.raises(SettingsError, match=missing):
        create_app(load_settings())


@pytest.mark.parametrize("value", ["0", "-1", "many"])
def test_limits_reject_zero_negative_and_text(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("HORIZON_LIMITS_TENANTS", value)

    with pytest.raises(SettingsError, match="HORIZON_LIMITS_TENANTS"):
        load_settings()


def _environment_values() -> dict[str, tuple[str, dict[str, Any]]]:
    """Environment directory → (its HORIZON_ENVIRONMENT, its api values), as the `horizon` chart reads them."""
    root = Path(__file__).resolve().parents[3] / "infra" / "environments"

    def read(path: Path) -> dict[str, Any]:
        return dict(yaml.safe_load(path.read_text(encoding="utf-8")))

    return {
        path.parent.name: (read(path)["global"]["environment"], read(path.parent / "api.values.yaml")["api"])
        for path in sorted(root.glob("*/horizon.values.yaml"))
    }


def test_every_deployed_environment_sets_every_limit() -> None:
    values = _environment_values()
    deployed = {env: api for env, (environment, api) in values.items() if environment not in LOCAL_ENVIRONMENTS}

    assert set(deployed) == {"sandbox", "dev", "staging", "production"}
    for env, v in deployed.items():
        limits = v.get("limits", {})
        assert set(limits) == set(LIMIT_NAMES), env
        assert all(isinstance(limits[name], int) and limits[name] > 0 for name in LIMIT_NAMES), env


def test_sandbox_limits_match_its_capacity_budget() -> None:
    # 13-hosting-substrates-and-sandbox §5.3: one run at a time, 5 000 series, 10 tenants, 50 MB uploads.
    limits = _environment_values()["sandbox"][1]["limits"]

    assert limits == {"series_per_run": 5000, "run_concurrency": 1, "tenants": 10, "upload_mb": 50}


def test_a_deployed_runtime_never_holds_the_provisioners_secret(
    deployed: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    refuse_job_credentials(load_settings())
    monkeypatch.setenv("HORIZON_KEYCLOAK_PROVISIONER_SECRET", "synthetic")
    with pytest.raises(SettingsError, match="PROVISIONER_SECRET.*the provisioner only"):
        refuse_job_credentials(load_settings())
    refuse_job_credentials(load_settings(), creates_tenants=True)
    monkeypatch.setenv("HORIZON_KEYCLOAK_MEMBERS_SECRET", "synthetic")  # never the identity worker's, there either
    with pytest.raises(SettingsError, match="identity worker only"):
        refuse_job_credentials(load_settings(), creates_tenants=True)


def test_a_deployed_runtime_never_holds_the_clickhouse_user_that_makes_users(
    deployed: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HORIZON_CH_PROVISIONER_PASSWORD", "synthetic")
    with pytest.raises(SettingsError, match="CH_PROVISIONER_PASSWORD.*the provisioner only"):
        refuse_job_credentials(load_settings())
    refuse_job_credentials(load_settings(), creates_tenants=True)


def test_only_the_identity_worker_starts_with_the_members_secret(
    deployed: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HORIZON_KEYCLOAK_MEMBERS_SECRET", "synthetic")
    with pytest.raises(SettingsError, match="identity worker only"):
        refuse_job_credentials(load_settings())
    refuse_job_credentials(load_settings(), manages_members=True)
    monkeypatch.setenv("HORIZON_KEYCLOAK_PROVISIONER_SECRET", "synthetic")  # never the operator's, there either
    with pytest.raises(SettingsError, match="PROVISIONER_SECRET.*the provisioner only"):
        refuse_job_credentials(load_settings(), manages_members=True)


def test_only_the_notifications_worker_starts_with_the_mail_password(
    deployed: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert not load_settings().mail_configured  # a deployed role never falls back to the local mail catcher
    for name, value in {"HOST": "smtp.example.test", "FROM": "a@example.test", "USER": "u", "STARTTLS": "true"}.items():
        monkeypatch.setenv(f"HORIZON_SMTP_{name}", value)
    with pytest.raises(SettingsError, match="or neither"):
        load_settings()
    monkeypatch.setenv("HORIZON_SMTP_PASSWORD", "synthetic")
    with pytest.raises(SettingsError, match="notifications worker only"):
        refuse_job_credentials(load_settings())
    refuse_job_credentials(load_settings(), sends_mail=True)


def test_mail_leaves_a_deployed_environment_over_tls_only(deployed: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_SMTP_HOST", "smtp.example.test")
    with pytest.raises(SettingsError, match="over TLS"):
        load_settings()
    monkeypatch.setenv("HORIZON_SMTP_SSL", "true")
    monkeypatch.setenv("HORIZON_SMTP_STARTTLS", "true")
    with pytest.raises(SettingsError, match="not both"):
        load_settings()


def test_the_local_stack_keeps_the_provisioners_secret_for_its_jobs() -> None:
    settings = load_settings()
    assert settings.is_local and settings.keycloak_provisioner_secret is not None
    refuse_job_credentials(settings)


def test_only_the_local_environments_shorten_the_audit_lock(deployed: None) -> None:
    assert load_settings().audit_lock_days is None  # deployed: as long as the audit log keeps the day's month


def test_local_audit_digests_are_locked_for_a_day() -> None:
    from horizon.core.db_roles import AUDITOR
    from horizon.core.settings import LOCAL_AUDIT_BUCKET

    settings = load_settings(local_database_role=AUDITOR)
    assert settings.audit_lock_days == 1
    assert settings.s3_bucket == LOCAL_AUDIT_BUCKET


@pytest.mark.parametrize(
    ("environment", "on"),
    [
        ("sandbox", True),
        ("dev", True),
        ("staging", True),
        ("production", True),
        ("local", False),
        ("ci", False),
        ("preview", False),
    ],
)
def test_runs_have_the_pretrained_models_where_the_lake_has_their_weights(
    deployed: None, monkeypatch: pytest.MonkeyPatch, environment: str, on: bool
) -> None:
    monkeypatch.setenv("HORIZON_ENVIRONMENT", environment)
    assert load_settings().runs_pretrained_models is on
    monkeypatch.setenv("HORIZON_PRETRAINED_MODELS", str(not on).lower())  # a person decides otherwise
    assert load_settings().runs_pretrained_models is not on
