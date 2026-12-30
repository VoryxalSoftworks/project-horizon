"""The committed API contract, `api/openapi.yaml` (09-api-design §1, issue #79)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from horizon.entrypoints import openapi

CONTRACT = Path(__file__).resolve().parents[2] / "api" / "openapi.yaml"
STALE = "api/openapi.yaml is out of date: run `uv run --project backend python -m horizon.entrypoints.openapi`"


def test_committed_contract_matches_the_app() -> None:
    assert CONTRACT.read_bytes() == openapi.render().encode(), STALE


def test_contract_is_openapi_3_1_with_the_v1_operations() -> None:
    contract = yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))
    assert contract["openapi"].startswith("3.1")
    assert "post" in contract["paths"]["/v1/uploads"]
    assert "get" in contract["paths"]["/v1/audit-events"]


def test_a_changed_recommendation_is_in_the_schema() -> None:
    contract = yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))
    adding = {
        path
        for path, item in contract["paths"].items()
        for operation in item.values()
        if "recommendations" in str(operation["responses"].get("409"))
    }
    assert adding == {
        "/v1/purchase-releases",
        "/v1/recommendations/{recommendation_id}/quantity",
        "/v1/recommendations:accept",
        "/v1/recommendations:reject",
        "/v1/recommendations:reopen",
        "/v1/transfer-releases",
    }
    answer = contract["paths"]["/v1/purchase-releases"]["post"]["responses"]["409"]
    added = answer["content"]["application/problem+json"]["schema"]["allOf"][1]["properties"]
    assert added["recommendations"]["items"] == {"$ref": "#/components/schemas/RecommendationOut"}
    assert {"nothing_to_release", "recommendation_changed"} <= set(added["code"]["enum"])


def test_the_generator_writes_the_file_the_repository_commits() -> None:
    assert openapi.contract_path() == CONTRACT


def test_writing_then_checking_succeeds_and_a_stale_contract_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "api" / "openapi.yaml"
    monkeypatch.setattr(openapi, "contract_path", lambda: path)

    assert openapi.main(["--check"]) == 1 and not path.exists(), "--check writes nothing"
    assert openapi.main([]) == 0
    assert openapi.main(["--check"]) == 0
    path.write_bytes(path.read_bytes() + b"stale: true\n")
    assert openapi.main(["--check"]) == 1
