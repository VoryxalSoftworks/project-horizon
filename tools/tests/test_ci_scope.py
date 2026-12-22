"""Which `ci` jobs a pull request runs (issue #338). Standard library and pytest only: the `workbot` job runs these."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))

import ci_scope  # noqa: E402

BACKEND = {"backend", "migrations", "integration", "coverage"}
ALL = {*BACKEND, "bridge-agent", "web", "infra", "preview"}


def jobs(*changed: str) -> set[str]:
    return {job for job in ci_scope.SKIPS if ci_scope.runs(job, changed)}


def test_every_heavy_job_is_covered() -> None:
    assert set(ci_scope.SKIPS) == ALL


def test_docs_only_change_skips_the_heavy_jobs() -> None:
    assert jobs("docs/01-architecture/02-data-platform.md", "README.md", ".github/roadmap/backlog/phase-0.toml") == set()


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("docs/03-engineering/testing-strategy.md", set()),
        ("backend/CLAUDE.md", set()),
        (".claude/skills/work/SKILL.md", set()),
        (".github/ISSUE_TEMPLATE/work-item.yml", set()),
        ("docs/03-engineering/canonical-contracts.md", BACKEND),
        ("docs/01-architecture/09-api-design.md", BACKEND),
        ("backend/src/horizon/modules/copilot/prompts/answer.md", BACKEND | {"preview"}),
        ("apps/web/src/main.tsx", {"web", "preview"}),
        ("packages/api-client-ts/src/index.ts", {"web", "preview"}),
        ("pnpm-lock.yaml", {"web", "preview"}),
        ("infra/terraform/envs/dev/main.tf", {"infra"}),
        ("infra/runner/Dockerfile", {"infra"}),
        ("infra/docker/compose.yaml", ALL - {"bridge-agent", "web"}),
        ("infra/helm/horizon-api/values.yaml", ALL - {"bridge-agent", "web"}),
        ("infra/environments/preview/api.values.yaml", ALL - {"bridge-agent", "web"}),
        ("backend/src/horizon/modules/catalog/api.py", BACKEND | {"preview"}),
        ("backend/src/horizon/core/settings.py", BACKEND | {"preview", "infra"}),
        ("backend/migrations/versions/0001_x.py", BACKEND | {"preview"}),
        ("backend/tests/core/test_cache.py", BACKEND),
        ("api/openapi.yaml", BACKEND | {"web", "preview"}),
        ("tools/check.py", {"infra"}),
        ("tools/lake_local.py", BACKEND | {"infra"}),
        ("tools/keycloak_local.py", BACKEND | {"infra"}),
        ("tools/new_module.py", BACKEND | {"infra"}),
        ("apps/bridge-agent/go.mod", ALL),
        ("benchmarks/datasets.toml", ALL),
        (".github/workflows/ci.yml", ALL),
        (".github/actions/x/action.yml", ALL),
        (".dockerignore", ALL),
        ("Makefile", ALL),
        ("something/new.txt", ALL),
    ],
)
def test_one_changed_path(path: str, expected: set[str]) -> None:
    assert jobs(path) == expected


def test_one_unlisted_file_among_docs_runs_everything() -> None:
    assert jobs("docs/glossary.md", "something/new.txt") == ALL


def test_changes_add_up() -> None:
    assert jobs("apps/web/index.html", "backend/tests/test_api.py", "README.md") == BACKEND | {"web", "preview"}


def test_no_changed_files_runs_everything() -> None:
    assert jobs() == ALL


@pytest.mark.parametrize("event", ["push", "merge_group", "workflow_dispatch", ""])
def test_push_and_merge_group_run_every_job(event: str) -> None:
    assert set(ci_scope.scope(event)) == ALL and all(ci_scope.scope(event).values())


# --------------------------------------------------------------------------- the diff


def git(root: Path, *args: str) -> None:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.test", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", *identity, *args], cwd=root, check=True, capture_output=True)


@pytest.fixture
def pull_request(tmp_path: Path) -> Path:
    """A checkout like `actions/checkout` makes: HEAD merges a branch into a base that moved on."""
    for name in ("docs/old.md", "backend/src/moved.py"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("a file with enough text in it to be found as a rename\n", encoding="utf-8")
    git(tmp_path, "init", "-b", "main")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-m", "base")
    git(tmp_path, "switch", "-c", "pr")
    return tmp_path


def merge(root: Path) -> None:
    git(root, "add", "-A")
    git(root, "commit", "-m", "change")
    git(root, "switch", "main")
    (root / "Makefile").write_text("only on the base branch\n", encoding="utf-8")
    git(root, "add", ".")
    git(root, "commit", "-m", "main moved on")
    git(root, "merge", "--no-ff", "-m", "merge", "pr")


def test_only_the_pull_requests_own_changes_count(pull_request: Path) -> None:
    (pull_request / "docs/página.md").write_text("new\n", encoding="utf-8")
    merge(pull_request)
    assert ci_scope.changed_files(pull_request) == ["docs/página.md"]
    assert not any(ci_scope.scope("pull_request", pull_request).values())


def test_a_rename_counts_as_both_paths(pull_request: Path) -> None:
    (pull_request / "backend/src/moved.py").rename(pull_request / "docs/moved.md")
    merge(pull_request)
    assert sorted(ci_scope.changed_files(pull_request)) == ["backend/src/moved.py", "docs/moved.md"]
    assert ci_scope.scope("pull_request", pull_request)["backend"]


def test_a_git_error_runs_everything(pull_request: Path, capsys: pytest.CaptureFixture[str]) -> None:
    result = ci_scope.scope("pull_request", pull_request)  # one commit: HEAD^1 does not exist
    assert set(result) == ALL and all(result.values())
    assert "::warning" in capsys.readouterr().out


def test_main_writes_the_job_outputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    assert ci_scope.main(["ci_scope.py", "push"]) == 0
    assert set(output.read_text(encoding="utf-8").splitlines()) == {f"{job}=true" for job in ALL}


# --------------------------------------------------------------------------- the lists against the repository

TOP_LEVEL = "docs|infra|tools|api|apps|packages|benchmarks"


def test_paths_read_by_backend_tests_run_the_backend_jobs() -> None:
    """A repository file that a backend test names or imports never skips the backend jobs. The path may be one string,
    `"docs/a.md"`, or joined parts, `"docs" / "a.md"`; an import counts when `tools/` has a module of that name."""
    sources = [*(ROOT / "backend/tests").rglob("*.py"), *(ROOT / "backend/src/horizon/modules").glob("*/tests/**/*.py")]
    named = set()
    for source in sources:
        text = source.read_text(encoding="utf-8")
        joined = re.sub(r"[\"']\s*/\s*[\"']", "/", text)
        named |= set(re.findall(rf"[\"']((?:{TOP_LEVEL})/[\w./-]+)[\"']", joined))
        named |= {f"tools/{module}.py" for module in re.findall(r"^\s*(?:from|import) (\w+)", text, re.MULTILINE)}
    named = {path for path in named if (ROOT / path).is_file()}
    assert set(ci_scope.BACKEND_READS) - {"backend/src/*"} <= named, "the scan finds every known read"
    assert {path for path in named if not BACKEND <= jobs(path)} == set()


def test_every_exception_exists() -> None:
    for _, exceptions in ci_scope.SKIPS.values():
        assert all((ROOT / path.removesuffix("/*")).exists() for path in exceptions)


def test_images_copy_nothing_the_preview_job_skips() -> None:
    """The preview images are built from what .dockerignore lets through."""
    allowed = [line[1:] for line in (ROOT / ".dockerignore").read_text(encoding="utf-8").split() if line.startswith("!")]
    assert allowed
    for pattern in allowed:
        assert "preview" in jobs(pattern.replace("**", "x.py")), pattern
