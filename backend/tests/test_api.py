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
        assert client.get("/version").json() == {"version": "0.5.0", "commit": "abc123", "environment": "ci"}


def test_no_range_is_offered_above_the_series() -> None:
    """The range of a group is not the sum of its series' ranges (04-forecasting-engine §9). Until ranges come from
    sample paths (#401), only one series' route has quantiles."""
    contract = create_app(load_settings(), readiness_checks={}).openapi()

    def names(node: object, seen: frozenset[str]) -> set[str]:
        if isinstance(node, list):
            return {name for item in node for name in names(item, seen)}
        if not isinstance(node, dict):
            return set()
        found = set(node.get("properties", {}))
        for key, value in node.items():
            if key == "$ref" and value not in seen:
                schema = contract["components"]["schemas"][value.rsplit("/", 1)[1]]
                found |= names(schema, seen | {value})
            else:
                found |= names(value, seen)
        return found

    offered = {
        path
        for path, methods in contract["paths"].items()
        for route in methods.values()
        if "quantiles" in names(route.get("responses", {}), frozenset())
    }
    assert offered == {"/v1/forecast-runs/{run_id}/series/{series_id}"}
