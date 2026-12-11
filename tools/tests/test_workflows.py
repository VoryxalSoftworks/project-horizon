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
        if value not in (RUNNER, MATRIX_RUNNER)
    ]
    assert not wrong, f"runs-on must be {RUNNER}:\n" + "\n".join(wrong)


def test_only_quickstart_uses_a_matrix_runner() -> None:
    matrix_jobs = {name for name, _, value in runs_on_lines() if value == MATRIX_RUNNER}
    assert matrix_jobs <= {"quickstart.yml"}, f"unexpected matrix runners: {sorted(matrix_jobs)}"


def test_quickstart_matrix_skips_hosted_only_os() -> None:
    """With HORIZON_RUNNER set, the matrix is that runner alone: no Windows or macOS legs."""
    text = (ROOT / ".github" / "workflows" / "quickstart.yml").read_text(encoding="utf-8")
    match = re.search(r"^\s*os:\s*\$\{\{(.+)\}\}\s*$", text, re.MULTILINE)
    assert match, "quickstart.yml has no matrix os expression"
    expression = match.group(1).strip()
    first, _, fallback = expression.partition("||")
    assert first.strip() == "vars.HORIZON_RUNNER && fromJSON(format('[\"{0}\"]', vars.HORIZON_RUNNER))"
    assert "ubuntu-latest" in fallback and "windows-latest" in fallback
