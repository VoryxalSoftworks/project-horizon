"""Runner selection in the GitHub Actions workflows (issue #199).

While the repository is private, jobs run on a self-hosted runner named by the `HORIZON_RUNNER`
repository variable; unset, they fall back to GitHub-hosted runners. Standard library and pytest only,
so the CI `workbot` job runs these without installing the backend.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))

RUNNER = "${{ vars.HORIZON_RUNNER || 'ubuntu-latest' }}"
# Jobs that bind fixed host ports (service containers, the kind cluster) share the main runner, one at a
# time; every other job goes to a pool of runners that take jobs in parallel (issue #217).
POOL_RUNNER = (
    "${{ vars.HORIZON_RUNNER_POOL || vars.HORIZON_RUNNER || 'ubuntu-latest' }}"
)
EXCLUSIVE_JOBS = {
    ("ci.yml", "migrations"),
    ("ci.yml", "integration"),
    ("ci.yml", "preview"),
}
# Short jobs that start no containers (issue #207): a second runner takes them, so they never wait behind CI.
LIGHT_RUNNER = (
    "${{ vars.HORIZON_RUNNER_LIGHT || vars.HORIZON_RUNNER || 'ubuntu-latest' }}"
)
LIGHT_WORKFLOWS = {
    "workbot.yml",
    "workbot-sweep.yml",
    "roadmap-progress.yml",
    "ai-review.yml",
}
MATRIX_RUNNER = (
    "${{ matrix.os }}"  # quickstart: its matrix picks the runner (see below)
)


def runs_on_lines() -> list[tuple[str, int, str]]:
    """Every `runs-on:` value as (workflow, line number, value)."""
    return [(name, number, value) for name, _, number, value in runs_on_jobs()]


def runs_on_jobs() -> list[tuple[str, str, int, str]]:
    """Every `runs-on:` value as (workflow, job id, line number, value)."""
    found = []
    for path in WORKFLOWS:
        job = ""
        for number, line in enumerate(
            path.read_text(encoding="utf-8").splitlines(), start=1
        ):
            if header := re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line):
                job = header.group(1)
            if match := re.match(r"\s*runs-on:\s*(.+?)\s*$", line):
                found.append((path.name, job, number, match.group(1)))
    return found


def job_text(workflow: str, job: str) -> str:
    """The lines of one job in a workflow file."""
    text = (ROOT / ".github" / "workflows" / workflow).read_text(encoding="utf-8")
    match = re.search(
        rf"^  {re.escape(job)}:\s*$(.*?)(?=^  [A-Za-z0-9_-]+:\s*$|\Z)",
        text,
        re.MULTILINE | re.DOTALL,
    )
    assert match, f"{workflow} has no job {job}"
    return match.group(1)


BINDS_HOST_PORTS = re.compile(
    r"^\s+(services|container):|kind-action|kind (create|load)|--port|:8000\b",
    re.MULTILINE,
)


def test_workflows_found() -> None:
    assert WORKFLOWS, ".github/workflows has no workflow files"
    assert runs_on_lines(), "no runs-on lines found"


def test_jobs_that_bind_host_ports_use_the_main_runner() -> None:
    wrong = [
        f"{name}:{number} {job}: runs-on: {value}"
        for name, job, number, value in runs_on_jobs()
        if (name, job) in EXCLUSIVE_JOBS and value != RUNNER
    ]
    assert not wrong, f"runs-on must be {RUNNER}:\n" + "\n".join(wrong)
    assert {(name, job) for name, job, _, _ in runs_on_jobs()} >= EXCLUSIVE_JOBS


def test_other_jobs_use_the_pool() -> None:
    wrong = [
        f"{name}:{number} {job}: runs-on: {value}"
        for name, job, number, value in runs_on_jobs()
        if name not in LIGHT_WORKFLOWS
        and (name, job) not in EXCLUSIVE_JOBS
        and value not in (POOL_RUNNER, MATRIX_RUNNER)
    ]
    assert not wrong, f"runs-on must be {POOL_RUNNER}:\n" + "\n".join(wrong)


def test_pool_jobs_bind_no_host_ports() -> None:
    """Pool runners take jobs in parallel; two jobs binding the same host port would clash."""
    clashing = [
        f"{name} {job}"
        for name, job, _, value in runs_on_jobs()
        if value == POOL_RUNNER and BINDS_HOST_PORTS.search(job_text(name, job))
    ]
    assert not clashing, "jobs on the pool bind host ports: " + ", ".join(clashing)


def test_jobs_listed_as_exclusive_do_bind_host_ports() -> None:
    """Keeps EXCLUSIVE_JOBS honest: a job that stops binding ports should move to the pool."""
    for name, job in sorted(EXCLUSIVE_JOBS):
        assert BINDS_HOST_PORTS.search(job_text(name, job)), (
            f"{name} {job} binds no host ports"
        )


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
        assert not re.search(
            r"^\s+(services|container):|docker |kind-action", text, re.MULTILINE
        ), name


def test_only_quickstart_uses_a_matrix_runner() -> None:
    matrix_jobs = {name for name, _, value in runs_on_lines() if value == MATRIX_RUNNER}
    assert matrix_jobs <= {"quickstart.yml"}, (
        f"unexpected matrix runners: {sorted(matrix_jobs)}"
    )


def test_quickstart_matrix_skips_hosted_only_os() -> None:
    """With HORIZON_RUNNER set, the matrix is that runner alone: no Windows or macOS legs."""
    text = (ROOT / ".github" / "workflows" / "quickstart.yml").read_text(
        encoding="utf-8"
    )
    match = re.search(r"^\s*os:\s*\$\{\{(.+)\}\}\s*$", text, re.MULTILINE)
    assert match, "quickstart.yml has no matrix os expression"
    expression = match.group(1).strip()
    first, _, fallback = expression.partition("||")
    assert (
        first.strip()
        == "vars.HORIZON_RUNNER && fromJSON(format('[\"{0}\"]', vars.HORIZON_RUNNER))"
    )
    assert "ubuntu-latest" in fallback and "windows-latest" in fallback
