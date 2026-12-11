import os
import subprocess
import sys

import pytest

from horizon.core.settings import Settings, SettingsError, load_settings


def test_settings_read_horizon_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_ENVIRONMENT", "staging")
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


def test_deployed_environment_starts_without_connection_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    # Until infra sets them, a deployed role starts and /readyz reports the dependency as not_configured.
    monkeypatch.setenv("HORIZON_ENVIRONMENT", "sandbox")

    settings = load_settings()

    assert not (settings.database_configured or settings.cache_configured or settings.object_storage_configured)
    assert settings.pg_host is None and settings.s3_access_key is None and settings.s3_endpoint is None


def test_partial_database_settings_are_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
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
