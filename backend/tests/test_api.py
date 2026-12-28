import pytest
from fastapi.testclient import TestClient

from horizon import __version__
from horizon.core.settings import load_settings
from horizon.entrypoints.api import create_app


def test_liveness() -> None:
    with TestClient(create_app(load_settings(), readiness_checks={})) as client:
        assert client.get("/healthz").json() == {"status": "ok"}


def test_version_reports_build_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_COMMIT", "abc123")
    monkeypatch.setenv("HORIZON_ENVIRONMENT", "ci")

    with TestClient(create_app(load_settings(), readiness_checks={})) as client:
        assert client.get("/version").json() == {"version": __version__, "commit": "abc123", "environment": "ci"}


def test_ranges_above_the_series_come_only_from_the_ranges_routes() -> None:
    """The range of a group is not the sum of its series' ranges (04-forecasting-engine §9). Those of a group come
    from the errors of its series (#401), and no other route has quantiles but that of one series. The rows of the
    planning grid have a low and a high value (#418)."""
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
        if {"quantiles", "low", "high"} & names(route.get("responses", {}), frozenset())
    }
    assert offered == {
        "/v1/forecast-runs/{run_id}/series/{series_id}",
        "/v1/forecast-runs/{run_id}/ranges",
        "/v1/plan-versions/{plan_version_id}/grid:ranges",
    }
