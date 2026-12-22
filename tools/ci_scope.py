"""Decide which `ci` jobs a pull request can affect (issue #338).

The `changes` job of .github/workflows/ci.yml runs this first and each heavy job reads its own output:

    python tools/ci_scope.py <event name>     # writes `<job>=true|false` lines to $GITHUB_OUTPUT

A job is skipped only when every changed file is on that job's list of paths that cannot affect it. Everything
else runs it: a path on no list, a workflow change, an empty diff, a git error, and any event but a pull request
(a push to `main` or a merge group runs every job). When unsure, leave a path off the lists.

A job skipped this way still posts a check run, concluded `skipped`, which the ruleset, merge-when-ready and
workbot count as green. `docs`, `secrets` and `workbot` always run, so they are not listed here.
Standard library only: the runner has no project environment yet.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterable
from fnmatch import fnmatchcase
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Patterns are matched with fnmatch on the whole path, so `*` also crosses `/`: `docs/*` is everything under docs.
PROSE = ("docs/*", "*.md", "LICENSE", ".claude/*", ".github/roadmap/*", ".github/ISSUE_TEMPLATE/*")
WEB = ("apps/web/*", "packages/*", "package.json", "pnpm-lock.yaml", "pnpm-workspace.yaml")
TERRAFORM_AND_RUNNER = ("infra/terraform/*", "infra/runner/*")

BACKEND_SKIPS = (*PROSE, *WEB, *TERRAFORM_AND_RUNNER, "tools/*")
# Files the backend code ships or its tests read, although a pattern above matches them (test_ci_scope.py finds new ones).
BACKEND_READS = (
    "backend/src/*",
    "docs/01-architecture/09-api-design.md",
    "docs/03-engineering/canonical-contracts.md",
    "tools/keycloak_local.py",
    "tools/lake_local.py",
    "tools/new_module.py",
)

# job -> (paths that cannot affect it, exceptions that can)
SKIPS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "backend": (BACKEND_SKIPS, BACKEND_READS),
    "migrations": (BACKEND_SKIPS, BACKEND_READS),
    "integration": (BACKEND_SKIPS, BACKEND_READS),
    "coverage": (BACKEND_SKIPS, BACKEND_READS),
    "bridge-agent": ((*PROSE, *WEB, "backend/*", "infra/*", "api/*", "tools/*"), ()),
    "web": ((*PROSE, "backend/*", "infra/*", "tools/*"), ()),
    # tools/tests/test_helm_values.py, which this job runs, reads the settings class.
    "infra": ((*PROSE, *WEB, "backend/*", "api/*"), ("backend/src/horizon/core/settings.py",)),
    # It builds the web image too, so the web app is not on its list.
    "preview": ((*PROSE, *TERRAFORM_AND_RUNNER, "backend/tests/*", "tools/*"), ("backend/src/*",)),
}


def _matches(path: str, patterns: Iterable[str]) -> bool:
    return any(fnmatchcase(path, pattern) for pattern in patterns)


def runs(job: str, changed: Iterable[str]) -> bool:
    """Whether ``job`` must run for these changed files. No files at all means the diff is not to be trusted."""
    skips, exceptions = SKIPS[job]
    files = list(changed)
    return not files or any(_matches(f, exceptions) or not _matches(f, skips) for f in files)


def changed_files(root: Path = ROOT) -> list[str]:
    """What the checked-out merge commit changes on its base branch. A rename counts as both of its paths."""
    diff = subprocess.run(
        ["git", "diff", "--name-only", "--no-renames", "-z", "HEAD^1", "HEAD"],
        cwd=root, capture_output=True, check=True,
    )
    return [name for name in diff.stdout.decode("utf-8", errors="replace").split("\0") if name]


def scope(event: str, root: Path = ROOT) -> dict[str, bool]:
    if event != "pull_request":
        return dict.fromkeys(SKIPS, True)
    try:
        changed = changed_files(root)
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"::warning title=Every job runs::the changed files are unknown ({exc})")
        changed = []
    return {job: runs(job, changed) for job in SKIPS}


def main(argv: list[str]) -> int:
    lines = [f"{job}={str(run).lower()}" for job, run in scope(argv[1] if len(argv) > 1 else "").items()]
    print("\n".join(lines))
    if output := os.environ.get("GITHUB_OUTPUT"):
        with open(output, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
