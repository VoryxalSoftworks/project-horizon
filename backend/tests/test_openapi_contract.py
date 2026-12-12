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
