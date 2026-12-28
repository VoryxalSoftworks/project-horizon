"""The CI step that flags breaking changes in the API contract (issue #79, 09-api-design §1).

oasdiff does the comparison; these tests pin how the required `backend` job calls it. Standard library and
pytest only, so the CI `workbot` job runs them without installing the backend.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STEP_NAME = "Breaking changes in the API contract"


def breaking_step() -> str:
    """The step's text, taken from the `backend` job: the `main` ruleset requires that job."""
    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    backend = workflow.split("\n  backend:\n", 1)[1].split("\n  migrations:\n", 1)[0]
    assert STEP_NAME in backend, "the backend job has no breaking-change step"
    return backend.split(STEP_NAME, 1)[1].split("\n      - ", 1)[0]


def test_breaking_change_fails_without_a_version_change() -> None:
    step = breaking_step()
    assert re.search(r"tufin/oasdiff:v[\d.]+@sha256:[0-9a-f]{64}", step), "pin the image by tag and digest"
    assert "--fail-on MISSING-VERSION-BUMP" in step
    assert "continue-on-error" not in step and "|| true" not in step
    assert re.search(r"--fail-on MISSING-VERSION-BUMP \|\| \{.*__version__.*\bexit \"\$code\"\n", step, re.S), "it says what to do"
    assert "if: ${{ !cancelled() && github.event_name != 'push' }}" in step, "it must run on every pull request"


def test_the_base_branch_contract_is_compared_with_the_pull_requests() -> None:
    step = breaking_step()
    assert "github.event.pull_request.base.sha" in step and "github.event.merge_group.base_sha" in step
    assert 'git show "$BASE_SHA:api/openapi.yaml"' in step
    assert "breaking /specs/openapi-base.yaml /specs/openapi-head.yaml" in step


def test_a_base_without_a_contract_skips_the_comparison() -> None:
    step = breaking_step()
    assert 'git cat-file -e "$BASE_SHA:api/openapi.yaml"' in step
    assert '"${BASE_SHA:?}"' in step, "an empty base must fail the step, not skip it"
