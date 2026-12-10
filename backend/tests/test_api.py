from fastapi.testclient import TestClient

from horizon.entrypoints.api import app

client = TestClient(app)


def test_health_and_readiness() -> None:
    assert client.get("/healthz").json() == {"status": "ok"}
    assert client.get("/readyz").json() == {"status": "ready"}


def test_version_reports_build_identity(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("HORIZON_COMMIT", "abc123")
    monkeypatch.setenv("HORIZON_ENVIRONMENT", "staging")
    assert client.get("/version").json() == {"version": "0.1.0", "commit": "abc123", "environment": "staging"}
