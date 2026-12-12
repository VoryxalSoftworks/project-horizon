"""The committed API contract, `api/openapi.yaml` (09-api-design §1, issue #79)."""

from __future__ import annotations

from pathlib import Path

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
