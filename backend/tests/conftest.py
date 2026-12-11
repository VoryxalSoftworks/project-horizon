"""Shared fixtures for the backend tests."""

import os

import pytest


@pytest.fixture(autouse=True)
def _clean_horizon_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test starts from the local defaults, whatever HORIZON_* the shell exports."""
    for name in list(os.environ):
        if name.upper().startswith("HORIZON_"):
            monkeypatch.delenv(name)


# What every deployed environment must set (infra/environments/<env>/api.values.yaml renders them).
DEPLOYED_LIMITS = {
    "HORIZON_LIMITS_SERIES_PER_RUN": "5000",
    "HORIZON_LIMITS_RUN_CONCURRENCY": "1",
    "HORIZON_LIMITS_TENANTS": "10",
    "HORIZON_LIMITS_UPLOAD_MB": "50",
}


@pytest.fixture
def deployed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deployed environment (staging) with its required limits and no connection settings."""
    monkeypatch.setenv("HORIZON_ENVIRONMENT", "staging")
    for name, value in DEPLOYED_LIMITS.items():
        monkeypatch.setenv(name, value)
