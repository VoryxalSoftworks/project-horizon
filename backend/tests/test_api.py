import pytest
from fastapi.testclient import TestClient

from horizon.core.settings import load_settings
from horizon.entrypoints.api import create_app


def test_liveness() -> None:
    with TestClient(create_app(load_settings(), readiness_checks={})) as client:
        assert client.get("/healthz").json() == {"status": "ok"}


def test_version_reports_build_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_COMMIT", "abc123")
    monkeypatch.setenv("HORIZON_ENVIRONMENT", "ci")

    with TestClient(create_app(load_settings(), readiness_checks={})) as client:
        assert client.get("/version").json() == {"version": "0.4.0", "commit": "abc123", "environment": "ci"}
