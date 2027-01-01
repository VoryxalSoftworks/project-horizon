"""Which `ci` jobs a change runs (issues #338, #356). Standard library and pytest only: the `workbot` job runs these."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))

import ci_scope  # noqa: E402

BACKEND = {"backend", "integration", "coverage"}
AGENT = {"bridge-agent", "agent-databases"}
PACKAGES = {"agent-linux", "agent-windows"}
ALL = {*BACKEND, "web", "infra", "preview", *AGENT, *PACKAGES}


def jobs(*changed: str) -> set[str]:
    return {job for job in ci_scope.SKIPS if ci_scope.runs(job, changed)}


def test_every_heavy_job_is_covered() -> None:
    assert set(ci_scope.SKIPS) == ALL


def test_docs_only_change_skips_the_heavy_jobs() -> None:
    assert jobs("docs/01-architecture/05-planning-engine.md", "README.md", ".github/roadmap/backlog/phase-0.toml") == set()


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
        ("apps/console/src/main.tsx", {"web", "preview"}),
        ("apps/portal/src/main.tsx", {"web", "preview"}),
        ("packages/api-client-ts/src/index.ts", {"web", "preview"}),
        ("packages/semantic-model/v1.yaml", BACKEND | {"web", "preview"}),
        ("pnpm-lock.yaml", {"web", "preview"}),
        ("infra/terraform/envs/dev/main.tf", {"infra"}),
        ("infra/runner/Dockerfile", {"infra"}),
        ("infra/docker/compose.yaml", ALL - {"web", *AGENT, *PACKAGES}),
        ("infra/helm/horizon-api/values.yaml", ALL - {"web", *AGENT, *PACKAGES}),
        ("infra/environments/preview/api.values.yaml", ALL - {"web", *AGENT, *PACKAGES}),
        ("apps/bridge-agent/internal/config/config.go", ALL),
        ("backend/src/horizon/modules/catalog/api.py", BACKEND | {"preview"}),
        ("backend/src/horizon/core/settings.py", BACKEND | {"preview", "infra"}),
        ("backend/migrations/versions/0001_x.py", BACKEND | {"preview"}),
        ("backend/tests/core/test_cache.py", BACKEND),
        ("backend/tests/migrations/portal_tenant.py", BACKEND | {"preview"}),
        ("api/openapi.yaml", BACKEND | {"web", "preview", *AGENT}),
        ("tools/check.py", {"infra"}),
        ("tools/lake_local.py", BACKEND | {"infra", "preview"}),
        ("tools/keycloak_local.py", BACKEND | {"infra", "preview"}),
        ("tools/new_module.py", BACKEND | {"infra"}),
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


@pytest.mark.parametrize("event", ["merge_group", "workflow_dispatch", ""])
def test_any_other_event_runs_every_job(event: str) -> None:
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
    assert ci_scope.main(["ci_scope.py", "merge_group"]) == 0
    assert set(output.read_text(encoding="utf-8").splitlines()) == {f"{job}=true" for job in ALL}


# --------------------------------------------------------------------------- a push to main

PASSED = dict.fromkeys(ALL - {"integration"} | {f"integration ({part})" for part in (1, 2, 3, 4, 5)}, "success")


class Main:
    """A checkout of `main` at the squash of pull request 7, and GitHub's answers about it."""

    def __init__(self, root: Path) -> None:
        self.root = root
        git(root, "init", "-b", "main")
        for name, title in (("a.txt", "feat: the parent (#6)"), ("b.txt", "feat: a change (#7)")):
            (root / name).write_text(name, encoding="utf-8")
            git(root, "add", ".")
            git(root, "commit", "-m", title)
        self.sha, self.parent, self.tree = (ci_scope.git(root, "rev-parse", r) for r in ("HEAD", "HEAD^1", "HEAD^{tree}"))
        self.pull = {"merged": True, "merge_commit_sha": self.sha, "head": {"sha": "head"}}
        self.behind_by = 0
        self.jobs = dict(PASSED)
        self.runs = {("head", "pull_request"): ["success"], (self.parent, "push"): ["success"]}  # oldest first

    def api(self, path: str) -> Any:
        if path == "pulls/7":
            return self.pull
        if path == "git/commits/head":
            return {"tree": {"sha": self.tree}}
        if path == f"compare/{self.parent}...head":
            return {"behind_by": self.behind_by}
        if match := re.fullmatch(r"actions/workflows/ci\.yml/runs\?head_sha=(\w+)&event=(\w+)", path):
            ended = self.runs.get((match[1], match[2]), [])
            return {"workflow_runs": [{"id": 90 + n, "conclusion": how} for n, how in enumerate(ended)][::-1]}
        if path == "actions/runs/90/jobs?per_page=100":
            return {"jobs": [{"name": name, "conclusion": how} for name, how in self.jobs.items()]}
        raise AssertionError(path)

    def running(self) -> set[str]:
        return {job for job, run in ci_scope.scope("push", self.root, self.api).items() if run}


@pytest.fixture
def main_branch(tmp_path: Path) -> Main:
    return Main(tmp_path)


def test_a_push_to_main_with_the_files_of_its_green_pull_request_skips_the_heavy_jobs(main_branch: Main) -> None:
    assert main_branch.running() == set()


def test_a_job_the_pull_request_skipped_is_proven_by_a_green_parent(main_branch: Main) -> None:
    main_branch.jobs |= {"web": "skipped", "infra": "skipped"}
    assert main_branch.running() == set()


@pytest.mark.parametrize("parent", [[], ["failure"], ["success", "failure"], [None], ["cancelled"]])
def test_a_job_the_pull_request_skipped_runs_after_a_parent_that_is_not_green(
    main_branch: Main, parent: list[str | None]
) -> None:
    """A documentation change after a merge that broke `main` must not turn it green (#349)."""
    main_branch.jobs = {**dict.fromkeys(ALL, "skipped"), "web": "success"}
    main_branch.runs[(main_branch.parent, "push")] = parent
    assert main_branch.running() == ALL - {"web"}


def test_every_part_of_a_matrix_job_must_have_passed(main_branch: Main) -> None:
    main_branch.jobs["integration (2)"] = "cancelled"
    assert main_branch.running() == {"integration", "coverage"}


def test_a_job_the_pull_request_did_not_have_runs(main_branch: Main) -> None:
    del main_branch.jobs["infra"]
    assert main_branch.running() == {"infra"}


@pytest.mark.parametrize("ended", [[], ["failure"], ["success", "cancelled"], ["success", None]])
def test_a_pull_request_without_a_green_run_proves_nothing(main_branch: Main, ended: list[str | None]) -> None:
    main_branch.runs[("head", "pull_request")] = ended
    assert main_branch.running() == ALL


def test_other_files_than_the_pull_requests_run_everything(main_branch: Main) -> None:
    main_branch.tree = "0" * 40
    assert main_branch.running() == ALL


def test_a_pull_request_behind_main_proves_nothing(main_branch: Main) -> None:
    main_branch.behind_by = 1
    assert main_branch.running() == ALL


@pytest.mark.parametrize("change", [{"merged": False}, {"merge_commit_sha": "another"}])
def test_a_commit_that_only_names_a_pull_request_runs_everything(main_branch: Main, change: dict[str, Any]) -> None:
    main_branch.pull |= change
    assert main_branch.running() == ALL


def test_a_direct_push_runs_everything(main_branch: Main) -> None:
    (main_branch.root / "c.txt").write_text("c", encoding="utf-8")
    git(main_branch.root, "add", ".")
    git(main_branch.root, "commit", "-m", "fix: pushed by hand, see (#7) for why")
    assert main_branch.running() == ALL


def test_an_api_error_runs_everything(main_branch: Main, capsys: pytest.CaptureFixture[str]) -> None:
    def broken(path: str) -> Any:
        raise OSError("HTTP Error 502")

    assert all(ci_scope.scope("push", main_branch.root, broken).values())
    assert "::warning" in capsys.readouterr().out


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
    known = {"backend/src/*", "packages/semantic-model/*", "tools/api_breaking.py"}  # the last is a step of the job
    assert set(ci_scope.BACKEND_READS) - known <= named, "the scan finds every known read"
    assert {path for path in named if not BACKEND <= jobs(path)} == set()


def test_every_exception_exists() -> None:
    for _, exceptions in ci_scope.SKIPS.values():
        assert all((ROOT / path.removesuffix("/*")).exists() for path in exceptions)


def test_the_infra_job_runs_for_every_file_its_chart_tests_read() -> None:
    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    [listed] = re.findall(r"python -m pytest -q (tools/tests/test_helm_values\.py .+)", ci)
    read = set()
    for test in listed.split():
        source = (ROOT / test).read_text(encoding="utf-8")
        read |= set(re.findall(r'"(?:backend/src/horizon/)?((?:core|entrypoints|modules)/[\w/]+\.py)"', source))

    assert {"core/settings.py", "entrypoints/provisioner.py", "modules/tenancy/domain/tenant_requests.py"} <= read
    for path in read:
        assert "infra" in jobs(f"backend/src/horizon/{path}"), path


def test_the_preview_runs_for_every_file_its_script_runs() -> None:
    script = (ROOT / "infra/scripts/preview-workflow.sh").read_text(encoding="utf-8")
    direct = set(re.findall(r"python ((?:backend|tools)/\S+\.py)", script))
    inside = {f"{folder}/{name}" for folder, name in re.findall(r"\(cd (\S+) && uv run [^)]*?python (\w+\.py)", script)}
    assert "backend/tests/migrations/workflow.py" in direct and "backend/tests/core/http/keycloak_token.py" in inside
    for path in direct | inside:
        assert (ROOT / path).is_file(), path
        assert "preview" in jobs(path), path


def test_images_copy_nothing_the_preview_job_skips() -> None:
    """The preview images are built from what .dockerignore lets through, or an ignore file of the image's own."""
    ignores = [ROOT / ".dockerignore", *(ROOT / "infra/docker").glob("*.dockerignore")]
    allowed = [line[1:] for file in ignores for line in file.read_text(encoding="utf-8").split() if line.startswith("!")]
    assert allowed
    for pattern in allowed:
        assert "preview" in jobs(pattern.replace("**", "x.py")), pattern
