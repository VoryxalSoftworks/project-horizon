"""The comparison that flags breaking changes in the API contract (issues #79 and #648, 09-api-design §1).

oasdiff does it; these tests pin how `tools/api_breaking.py` calls it, and that the required `backend` job and the local
check both run that file. Standard library and pytest only, so the CI `workbot` job runs them without installing the
backend.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))

import api_breaking  # noqa: E402

STEP_NAME = "Breaking changes in the API contract"


def breaking_step() -> str:
    """The step's text, taken from the `backend` job: the `main` ruleset requires that job."""
    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    backend = workflow.split("\n  backend:\n", 1)[1].split("\n  integration:\n", 1)[0]
    assert STEP_NAME in backend, "the backend job has no breaking-change step"
    return backend.split(STEP_NAME, 1)[1].split("\n      - ", 1)[0]


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=root, check=True,
                          capture_output=True, encoding="utf-8").stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """Its first commit has no contract, and the second has the one called `base`."""
    git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "a").write_text("1", encoding="utf-8")
    git(tmp_path, "add", "."), git(tmp_path, "commit", "-qm", "no contract")
    contract = tmp_path / api_breaking.CONTRACT
    contract.parent.mkdir()
    contract.write_text("base é\n", encoding="utf-8")
    git(tmp_path, "add", "."), git(tmp_path, "commit", "-qm", "contract")
    contract.write_text("head\n", encoding="utf-8")
    return tmp_path


@pytest.fixture
def compared(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """What was given to oasdiff, which finds a break."""
    given: list[tuple[str, str]] = []
    monkeypatch.setattr(api_breaking, "docker_runs", lambda: True)
    monkeypatch.setattr(api_breaking, "oasdiff", lambda base, head: given.append((base, head)) or api_breaking.BREAKS)
    return given


def test_ci_runs_the_file_on_every_pull_request_with_its_base() -> None:
    step = breaking_step()
    assert "if: ${{ !cancelled() && github.event_name != 'push' }}" in step, "it must run on every pull request"
    assert "github.event.pull_request.base.sha" in step and "github.event.merge_group.base_sha" in step
    assert '"${BASE_SHA:?}"' in step, "an empty base must fail the step, not skip it"
    assert step.rstrip().endswith('\n          uv run --no-project python tools/api_breaking.py "$BASE_SHA"')
    assert "continue-on-error" not in step and "||" not in step.split("run: |")[1]


def test_the_comparison_is_defined_once() -> None:
    assert re.fullmatch(r"tufin/oasdiff:v[\d.]+@sha256:[0-9a-f]{64}", api_breaking.IMAGE), "pin it by tag and digest"
    for folder in (ROOT / ".github/workflows", ROOT / "tools"):
        named = [path.name for path in folder.glob("*.*") if path.is_file()
                 and "tufin/oasdiff" in path.read_text(encoding="utf-8")]
        assert named == (["api_breaking.py"] if folder.name == "tools" else [])


def test_oasdiff_fails_a_break_without_a_version_change(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def docker(command: list[str], **_: object) -> subprocess.CompletedProcess[bytes]:
        assert command[:4] == ["docker", "run", "--rm", "-v"] and command[5:] == [
            api_breaking.IMAGE, "breaking", "/specs/openapi-base.yaml", "/specs/openapi-head.yaml",
            "--fail-on", "MISSING-VERSION-BUMP"]
        folder = Path(command[4].removesuffix(":/specs:ro"))
        assert folder.parent == tmp_path, "Docker can mount RUNNER_TEMP in `ci`"
        assert (folder / "openapi-base.yaml").read_text(encoding="utf-8") == "b"
        assert (folder / "openapi-head.yaml").read_text(encoding="utf-8") == "h"
        return subprocess.CompletedProcess(command, 7)

    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setattr(api_breaking.subprocess, "run", docker)
    assert api_breaking.oasdiff("b", "h") == 7


@pytest.mark.parametrize(("in_ci", "prefix"), [("true", "::error::"), ("", "")])
def test_a_break_says_how_to_move_the_version(repo: Path, compared: list, monkeypatch: pytest.MonkeyPatch, capsys,
                                              in_ci: str, prefix: str) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", in_ci)
    assert api_breaking.compare(repo, git(repo, "rev-parse", "HEAD")) == 1
    assert compared == [("base é\n", "head\n")]
    said = capsys.readouterr().err
    assert said.startswith(f"{prefix}This breaks the API") and "__version__" in said and "entrypoints.openapi" in said


def test_a_fault_of_the_tool_fails_and_says_nothing_of_a_version(repo: Path, monkeypatch: pytest.MonkeyPatch, capsys
                                                                 ) -> None:
    monkeypatch.setattr(api_breaking, "docker_runs", lambda: True)
    monkeypatch.setattr(api_breaking, "oasdiff", lambda base, head: 125)
    assert api_breaking.compare(repo, "HEAD") == 125
    assert "version" not in capsys.readouterr().err


def test_docker_that_does_not_run_is_a_fault_and_no_break(repo: Path, compared: list, monkeypatch: pytest.MonkeyPatch,
                                                         capsys) -> None:
    """Its client exits with 1 then, as oasdiff does for a break."""
    monkeypatch.setattr(api_breaking, "docker_runs", lambda: False)
    assert api_breaking.compare(repo, "HEAD") == api_breaking.FAULT != api_breaking.BREAKS
    said = capsys.readouterr().err
    assert not compared and "Docker is not running" in said and "version" not in said


def test_a_base_without_a_contract_skips_the_comparison(repo: Path, compared: list, capsys) -> None:
    assert api_breaking.compare(repo, "HEAD^") == 0
    assert not compared and "nothing to compare with" in capsys.readouterr().out


def test_an_unknown_or_empty_base_fails(repo: Path, compared: list, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api_breaking, "ROOT", repo)
    assert api_breaking.main(["0" * 40]) == 2
    assert api_breaking.main([""]) == 2
    assert api_breaking.main([]) == 2, "no origin/main here"
    assert not compared


def test_without_a_commit_it_is_where_the_branch_left_main(repo: Path, compared: list, monkeypatch: pytest.MonkeyPatch
                                                           ) -> None:
    monkeypatch.setattr(api_breaking, "ROOT", repo)
    git(repo, "branch", "work"), git(repo, "commit", "-qam", "someone else's")
    git(repo, "update-ref", "refs/remotes/origin/main", "main"), git(repo, "switch", "-q", "work")
    (repo / api_breaking.CONTRACT).write_text("mine\n", encoding="utf-8")
    assert api_breaking.main([]) == 1
    assert compared == [("base é\n", "mine\n")]


def test_while_main_is_being_joined_it_is_that_commit_of_main(repo: Path) -> None:
    """The contract has the version of `main` by then, which would hide a break of the branch."""
    git(repo, "commit", "-qam", "someone else's"), git(repo, "update-ref", "refs/remotes/origin/main", "main")
    git(repo, "switch", "-qc", "work", "HEAD^")
    (repo / "a").write_text("2", encoding="utf-8")
    git(repo, "commit", "-qam", "work")
    left = git(repo, "rev-parse", "HEAD^")
    assert api_breaking.where_it_left_main(repo) == left
    git(repo, "merge", "-q", "--no-commit", "--no-ff", "origin/main")
    assert api_breaking.where_it_left_main(repo) == git(repo, "rev-parse", "origin/main") != left
