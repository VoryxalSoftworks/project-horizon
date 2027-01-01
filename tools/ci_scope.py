"""Decide which `ci` jobs a change needs (issues #338 and #356).

The `changes` job of .github/workflows/ci.yml runs this first and each heavy job reads its own output:

    python tools/ci_scope.py <event name>     # writes `<job>=true|false` lines to $GITHUB_OUTPUT

**A pull request** skips a job only when every changed file is on that job's list of paths that cannot affect it.
Everything else runs it: a path on no list, a workflow change, an empty diff, a git error. When unsure, leave a path
off the lists.

**A push to `main`** skips a job only when it is already proven for exactly these files, because workbot takes a green
run on `main` as proof of an issue's code (#349). The commit must be the squash of a pull request that contained its
parent, held the same files and passed `ci`. Then each job is proven in one of two ways:

- it ran there and succeeded, or
- it was skipped there, as the change cannot affect it, and `ci` passed on `main` at the parent commit.

So `main` is never green on a job that was broken before: a red parent runs every job the pull request skipped. A
commit pushed or merged in any other way, a missing answer and an API error run every job. So does a merge group.

A job skipped this way still posts a check run, concluded `skipped`, which the ruleset, merge-when-ready and
workbot count as green. `docs`, `secrets` and `workbot` always run, so they are not listed here.
Standard library only: the runner has no project environment yet.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.request
from collections.abc import Callable, Iterable
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]

# Patterns are matched with fnmatch on the whole path, so `*` also crosses `/`: `docs/*` is everything under docs.
PROSE = ("docs/*", "*.md", "LICENSE", ".claude/*", ".github/roadmap/*", ".github/ISSUE_TEMPLATE/*")
WEB = ("apps/web/*", "apps/console/*", "apps/portal/*", "packages/*", "package.json", "pnpm-lock.yaml",
       "pnpm-workspace.yaml")
TERRAFORM_AND_RUNNER = ("infra/terraform/*", "infra/runner/*")

BACKEND_SKIPS = (*PROSE, *WEB, *TERRAFORM_AND_RUNNER, "tools/*")
# Files the backend code ships or its tests read, although a pattern above matches them (test_ci_scope.py finds new ones).
BACKEND_READS = (
    "backend/src/*",
    "docs/01-architecture/02-data-platform.md",
    "docs/01-architecture/08-multi-tenancy-and-security.md",
    "docs/01-architecture/09-api-design.md",
    "docs/01-architecture/12-observability-and-reliability.md",
    "docs/03-engineering/canonical-contracts.md",
    "packages/semantic-model/*",
    "tools/api_breaking.py",  # a step of the `backend` job
    "tools/keycloak_local.py",
    "tools/lake_local.py",
    "tools/new_module.py",
)

# What infra/scripts/preview-workflow.sh runs from the lists below.
PREVIEW_READS = (
    "backend/src/*",
    "backend/tests/core/http/keycloak_support.py",
    "backend/tests/core/http/keycloak_token.py",
    "backend/tests/migrations/console_tenant.py",
    "backend/tests/migrations/local_database.py",
    "backend/tests/migrations/portal_tenant.py",
    "backend/tests/migrations/queues.py",
    "backend/tests/migrations/scheduled_start.py",
    "backend/tests/migrations/workflow.py",
    "tools/keycloak_local.py",
    "tools/lake_local.py",
)

# What the chart tests that the `infra` job runs (tools/tests/test_helm_values.py and those beside it) read of the backend.
INFRA_READS = (
    "backend/src/horizon/core/clickhouse_inserts.py",
    "backend/src/horizon/core/schedules.py",
    "backend/src/horizon/core/settings.py",
    "backend/src/horizon/entrypoints/provisioner.py",
    "backend/src/horizon/entrypoints/scheduler.py",
    "backend/src/horizon/entrypoints/worker.py",
    "backend/src/horizon/modules/tenancy/domain/tenant_requests.py",
)

# job -> (paths that cannot affect it, exceptions that can)
SKIPS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "backend": (BACKEND_SKIPS, BACKEND_READS),
    "integration": (BACKEND_SKIPS, BACKEND_READS),
    "coverage": (BACKEND_SKIPS, BACKEND_READS),
    "web": ((*PROSE, "backend/*", "infra/*", "tools/*"), ()),
    "infra": ((*PROSE, *WEB, "backend/*", "api/*"), INFRA_READS),
    # It builds the web image too, so the web app is not on its list.
    "preview": ((*PROSE, *TERRAFORM_AND_RUNNER, "backend/tests/*", "tools/*"), PREVIEW_READS),
    "bridge-agent": ((*PROSE, *WEB, "backend/*", "infra/*", "tools/*"), ()),
    "agent-databases": ((*PROSE, *WEB, "backend/*", "infra/*", "tools/*"), ()),
    "agent-linux": ((*PROSE, *WEB, "backend/*", "infra/*", "tools/*", "api/*"), ()),
    "agent-windows": ((*PROSE, *WEB, "backend/*", "infra/*", "tools/*", "api/*"), ()),
}
# `coverage` reports what these measured, so it runs whenever one of them does.
MEASURED = ("backend", "integration")

Api = Callable[[str], Any]  # a path of this repository's REST API -> its JSON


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


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, check=True, encoding="utf-8").stdout.strip()


def github(path: str) -> Any:
    request = urllib.request.Request(
        f"{os.environ['GITHUB_API_URL']}/repos/{os.environ['GITHUB_REPOSITORY']}/{path}",
        headers={"Authorization": f"Bearer {os.environ['GH_TOKEN']}", "Accept": "application/vnd.github+json"},
    )
    with urllib.request.urlopen(request, timeout=20) as response:  # noqa: S310 - GitHub's own address
        return json.load(response)


def passed_run(api: Api, sha: str, event: str) -> dict[str, Any] | None:
    """The newest `ci` run of a commit, if it succeeded."""
    runs = api(f"actions/workflows/ci.yml/runs?head_sha={sha}&event={event}")["workflow_runs"]
    newest = max(runs, key=lambda run: run["id"], default=None)
    return newest if newest and newest["conclusion"] == "success" else None


def proven(root: Path, api: Api) -> set[str]:
    """The jobs that already passed for exactly the files of the pushed commit (see the module's docstring)."""
    sha, parent, tree, title = git(root, "show", "-s", "--format=%H%n%P%n%T%n%s", "HEAD").split("\n")
    number = re.search(r"\(#(\d+)\)$", title)  # what GitHub and merge-when-ready end a squash's title with
    if not number or len(parent.split()) != 1:
        return set()
    pull = api(f"pulls/{number[1]}")
    if not pull["merged"] or pull["merge_commit_sha"] != sha:
        return set()
    head = pull["head"]["sha"]
    if api(f"git/commits/{head}")["tree"]["sha"] != tree or api(f"compare/{parent}...{head}")["behind_by"]:
        return set()
    run = passed_run(api, head, "pull_request")
    if run is None:
        return set()
    ended: dict[str, set[str]] = {}  # a matrix job is listed once per part, as `integration (1)`
    for job in api(f"actions/runs/{run['id']}/jobs?per_page=100")["jobs"]:
        ended.setdefault(job["name"].split(" (")[0], set()).add(job["conclusion"])
    done = {job for job in SKIPS if ended.get(job) == {"success"}}
    unaffected = {job for job in SKIPS if ended.get(job) == {"skipped"}}
    if unaffected and passed_run(api, parent, "push"):
        done |= unaffected
    return done


def pushed(root: Path, api: Api) -> dict[str, bool]:
    try:
        done = proven(root, api)
    except Exception as exc:  # whatever is missing or unexpected, the answer is to run
        print(f"::warning title=Every job runs::what the pull request proved is unknown ({exc!r})")
        done = set()
    result = {job: job not in done for job in SKIPS}
    result["coverage"] = any(result[job] for job in MEASURED)
    return result


def scope(event: str, root: Path = ROOT, api: Api = github) -> dict[str, bool]:
    if event == "push":
        return pushed(root, api)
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
