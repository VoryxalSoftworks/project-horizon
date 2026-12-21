"""Merge when ready: squash-merge pull requests into main once every check on the head commit passed.

ADR-0019 (issue #238). A pull request is merged when all of these hold, and left alone otherwise:
    open, based on `main`, not a draft, no `merge:hold` label
    up to date with `main` (the ruleset's strict status checks): a PR that is behind waits
    every check run on the head commit completed as success, neutral or skipped; a re-run replaces
      the earlier run of the same name in the same check suite, but a passing run elsewhere never hides
      a failing one
    the newest `ci` run of the head commit succeeded: a job with `needs` gets its check run only once
      those jobs are done, so "every check run so far" is not every check, and a cancelled run marks the rest as skipped
    the newest status of each context on the head commit is success
    every context the `main` ruleset requires (.github/governance/rulesets/main.json) is among them:
      `horizon/*` as a commit status (workbot posts those), every other one as a check run
No review approval is needed: Tier 2-3 changes can't pass `horizon/approval` without `plan:approved`.
This workflow's own check run is ignored. The merge passes `sha`, so a push after the check makes
GitHub refuse it instead of landing unchecked code.

Run by .github/workflows/merge-when-ready.yml with a GitHub App token, so the merge starts `ci`,
`deploy`, `roadmap-progress` and `workbot` like a human merge.

    py tools/governance/merge_when_ready.py [--repo OWNER/NAME] [--pr N] [--dry-run]
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import sys
from collections.abc import Sequence
from typing import Any

from _common import DEFAULT_REPO, ROOT, client, workbot

GitHubError = workbot.GitHubError

RULESET = ROOT / ".github" / "governance" / "rulesets" / "main.json"
OWN_WORKFLOW = ".github/workflows/merge-when-ready.yml"
OWN_JOB = "merge"
CI_WORKFLOW = "ci.yml"
HOLD_LABEL = "merge:hold"
STATUS_PREFIX = "horizon/"  # required contexts workbot posts as commit statuses, never as check runs
PASSED = ("success", "neutral", "skipped")


def required_contexts(path: pathlib.Path = RULESET) -> list[str]:
    """The status check contexts the `main` ruleset requires."""
    ruleset = json.loads(path.read_text(encoding="utf-8"))
    return [check["context"] for rule in ruleset["rules"] if rule["type"] == "required_status_checks"
            for check in rule["parameters"]["required_status_checks"]]


def decide(pr: dict, check_runs: list[dict], statuses: list[dict], required: Sequence[str], behind_by: int) -> list[str]:
    """Why the PR can't be merged yet; an empty list means merge it."""
    reasons = []
    if pr["state"] != "open":
        reasons.append("not open")
    if pr["base"]["ref"] != "main":
        reasons.append("not to main")
    if pr.get("draft"):
        reasons.append("draft")
    if HOLD_LABEL in {label["name"] for label in pr.get("labels", [])}:
        reasons.append(f"labelled {HOLD_LABEL}")
    if behind_by:
        reasons.append(f"behind main by {behind_by} commit(s): update the branch")

    # A re-run is a newer run of the same name in the same check suite. A run of the same name in another
    # suite (another workflow, perhaps one the PR added) is judged on its own, so it can't hide a failure.
    newest: dict[tuple[Any, str], dict] = {}
    for check in check_runs:
        key = ((check.get("check_suite") or {}).get("id"), check["name"])
        if key not in newest or check["id"] > newest[key]["id"]:
            newest[key] = check
    for check in sorted(newest.values(), key=lambda c: c["name"]):
        if check["status"] != "completed":
            reasons.append(f"{check['name']} is {check['status']}")
        elif check["conclusion"] not in PASSED:
            reasons.append(f"{check['name']} {check['conclusion']}")
    for s in statuses:  # the combined status already holds the newest one per context
        if s["state"] != "success":
            reasons.append(f"{s['context']} {s['state']}")
    run_names = {name for _, name in newest}
    status_names = {s["context"] for s in statuses}
    reasons += [f"{name} has not run" for name in required
                if name not in (status_names if name.startswith(STATUS_PREFIX) else run_names)]
    return reasons


def is_own_check_run(gh: Any, check: dict, workflow_of: dict[str, str]) -> bool:
    """Whether a check run is this workflow's own job; ``workflow_of`` caches run id -> workflow path."""
    if check.get("name") != OWN_JOB or (check.get("app") or {}).get("slug") != "github-actions":
        return False
    m = re.search(r"/actions/runs/(\d+)", check.get("details_url") or "")
    if not m:
        return False
    if m.group(1) not in workflow_of:
        try:
            workflow_of[m.group(1)] = gh.get(f"{gh.r}/actions/runs/{m.group(1)}").get("path", "")
        except GitHubError:
            return False
    return workflow_of[m.group(1)] == OWN_WORKFLOW


def evaluate(gh: Any, pr: dict, required: Sequence[str]) -> list[str]:
    sha = pr["head"]["sha"]
    workflow_of: dict[str, str] = {}
    runs = [c for c in gh.paginate(f"{gh.r}/commits/{sha}/check-runs") if not is_own_check_run(gh, c, workflow_of)]
    statuses = gh.get(f"{gh.r}/commits/{sha}/status").get("statuses", [])
    behind_by = gh.get(f"{gh.r}/compare/main...{sha}")["behind_by"]
    reasons = decide(pr, runs, statuses, required, behind_by)
    return reasons if ci_passed(gh, sha) else [*reasons, "ci has not passed"]


def ci_passed(gh: Any, sha: str) -> bool:
    """Whether the newest `ci` run of the pull request's head commit succeeded. No run yet means no."""
    runs = gh.get(f"{gh.r}/actions/workflows/{CI_WORKFLOW}/runs?head_sha={sha}&event=pull_request")["workflow_runs"]
    return bool(runs) and max(runs, key=lambda r: r["id"])["conclusion"] == "success"


def run(gh: Any, required: Sequence[str], number: int | None = None, dry_run: bool = False) -> int:
    prs = [gh.get(f"{gh.r}/pulls/{number}")] if number else list(gh.paginate(f"{gh.r}/pulls?state=open&base=main"))
    lines = []
    for pr in prs:
        n, sha = pr["number"], pr["head"]["sha"]
        reasons = evaluate(gh, pr, required)
        if reasons:
            line = f"#{n}: waiting: {'; '.join(reasons)}"
        elif dry_run:
            line = f"#{n}: ready (dry run, not merged)"
        else:
            try:
                gh.request("PUT", f"{gh.r}/pulls/{n}/merge",
                           {"merge_method": "squash", "sha": sha, "commit_title": f"{pr['title']} (#{n})"})
                line = f"#{n}: merged {sha[:7]}"
            except GitHubError as exc:  # e.g. 409 head moved, 405 not mergeable: the next run tries again
                line = f"#{n}: merge refused ({exc})"
                if os.environ.get("GITHUB_ACTIONS"):
                    print(f"::warning title=Merge refused::{line}")
        print(line)
        lines.append(line)
    if not prs:
        print("No open pull requests to main.")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("### merge-when-ready\n\n" + "".join(f"- {line}\n" for line in lines or ["no open PRs to main"]))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", help=f"OWNER/NAME (default: $GITHUB_REPOSITORY or {DEFAULT_REPO})")
    parser.add_argument("--pr", type=int, help="evaluate this pull request only")
    parser.add_argument("--dry-run", action="store_true", help="report what would merge, merge nothing")
    args = parser.parse_args(argv)
    # GH_TOKEN is the App token in the workflow. Prefer it, so a GITHUB_TOKEN in the environment (whose
    # merges start no workflow) is never used by mistake.
    token = os.environ.get("GH_TOKEN")
    gh = workbot.GitHub(token, args.repo or os.environ.get("GITHUB_REPOSITORY", DEFAULT_REPO)) if token else client(args.repo)
    return run(gh, required_contexts(), number=args.pr, dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
