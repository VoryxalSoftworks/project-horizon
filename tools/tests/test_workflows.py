"""Runner selection in the GitHub Actions workflows (issues #199, #331 and #333).

A pull request's checks run on its author's own PC unless `HORIZON_PR_RUNNERS` is `shared`. Every other job runs on a
self-hosted runner named by the `HORIZON_RUNNER` repository variable; unset, on GitHub-hosted runners. Standard library and pytest only,
so the CI `workbot` job runs these without installing the backend.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))

RUNNER = "${{ vars.HORIZON_RUNNER || 'ubuntu-latest' }}"
# A pull request from a branch of this repository, opened by a person, who also made this push: never a fork, a bot,
# someone else's commits, a push to main or a schedule.
AUTHOR = "github.event.pull_request.user.login"
OWN = (
    "vars.HORIZON_PR_RUNNERS != 'shared' && github.event_name == 'pull_request' && "
    "github.event.pull_request.head.repo.full_name == github.repository && "
    "github.event.pull_request.user.type != 'Bot' && "
    f"github.event.sender.login == {AUTHOR}"
)
PR_RUNNER = f"${{{{ {OWN} && format('horizon-ci-{{0}}', {AUTHOR}) || vars.HORIZON_RUNNER || 'ubuntu-latest' }}}}"
CONTRIBUTOR_WORKFLOWS = {"ci.yml", "quickstart.yml"}
# Short jobs that start no containers (issue #207): a second runner takes them, so they never wait behind CI.
LIGHT_RUNNER = "${{ vars.HORIZON_RUNNER_LIGHT || vars.HORIZON_RUNNER || 'ubuntu-latest' }}"
LIGHT_WORKFLOWS = {"workbot.yml", "workbot-sweep.yml", "roadmap-progress.yml", "ai-review.yml", "merge-when-ready.yml"}
MATRIX_RUNNER = "${{ matrix.os }}"  # quickstart: its matrix picks the runner (see below)


def runs_on_lines() -> list[tuple[str, int, str]]:
    """Every `runs-on:` value as (workflow, line number, value)."""
    found = []
    for path in WORKFLOWS:
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            match = re.match(r"\s*runs-on:\s*(.+?)\s*$", line)
            if match:
                found.append((path.name, number, match.group(1)))
    return found


def test_workflows_found() -> None:
    assert WORKFLOWS, ".github/workflows has no workflow files"
    assert runs_on_lines(), "no runs-on lines found"


def test_linux_jobs_use_runner_variable() -> None:
    wrong = [
        f"{name}:{number}: runs-on: {value}"
        for name, number, value in runs_on_lines()
        if name not in LIGHT_WORKFLOWS | CONTRIBUTOR_WORKFLOWS and value != RUNNER
    ]
    assert not wrong, f"runs-on must be {RUNNER}:\n" + "\n".join(wrong)


def test_pr_jobs_ask_for_the_authors_runner() -> None:
    values = [value for name, _, value in runs_on_lines() if name == "ci.yml"]
    assert values and set(values) == {PR_RUNNER}


def test_only_ci_and_quickstart_use_contributor_labels() -> None:
    """Workbot, merge, deploy and infra hold secrets or write access: they stay on the shared pools."""
    users = {
        path.name
        for path in WORKFLOWS
        if re.search(r"horizon-ci-|HORIZON_PR_RUNNERS", path.read_text(encoding="utf-8"))
    }
    assert users == CONTRIBUTOR_WORKFLOWS


def test_short_jobs_use_the_light_runner() -> None:
    wrong = [
        f"{name}:{number}: runs-on: {value}"
        for name, number, value in runs_on_lines()
        if name in LIGHT_WORKFLOWS and value != LIGHT_RUNNER
    ]
    assert not wrong, f"runs-on must be {LIGHT_RUNNER}:\n" + "\n".join(wrong)


def test_the_light_runner_never_starts_containers() -> None:
    """Service containers bind fixed host ports; two runners at once would clash on them."""
    for name in LIGHT_WORKFLOWS:
        text = (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")
        assert not re.search(r"^\s+(services|container):|docker |kind-action", text, re.MULTILINE), name


def test_only_quickstart_uses_a_matrix_runner() -> None:
    matrix_jobs = {name for name, _, value in runs_on_lines() if value == MATRIX_RUNNER}
    assert matrix_jobs <= {"quickstart.yml"}, f"unexpected matrix runners: {sorted(matrix_jobs)}"


def test_quickstart_matrix_skips_hosted_only_os() -> None:
    """On the author's PC or with HORIZON_RUNNER set, the matrix is that runner alone: no Windows or macOS legs."""
    text = (ROOT / ".github" / "workflows" / "quickstart.yml").read_text(encoding="utf-8")
    match = re.search(r"^\s*os:\s*\$\{\{(.+)\}\}\s*$", text, re.MULTILINE)
    assert match, "quickstart.yml has no matrix os expression"
    expression = match.group(1).strip()
    own, _, rest = expression.partition("||")
    assert own.strip() == f"{OWN} && fromJSON(format('[\"horizon-ci-{{0}}\"]', {AUTHOR}))"
    first, _, fallback = rest.partition("||")
    assert first.strip() == "vars.HORIZON_RUNNER && fromJSON(format('[\"{0}\"]', vars.HORIZON_RUNNER))"
    assert "ubuntu-latest" in fallback and "windows-latest" in fallback
