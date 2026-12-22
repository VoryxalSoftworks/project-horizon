"""Merge when ready: squash-merge green pull requests to main (issue #238, ADR-0019).

The decision runs on plain dicts shaped like GitHub's API answers, and the client against a fake, never
the network. Standard library and pytest only, so the CI `workbot` job runs them without installing the backend.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools" / "governance"))

import merge_when_ready as mwr  # noqa: E402

WORKFLOW = ROOT / ".github" / "workflows" / "merge-when-ready.yml"
SHA = "a" * 40
REQUIRED = ["backend", "workbot", "horizon/approval"]


def pr(**over) -> dict:
    base = {"number": 7, "title": "feat(x): y", "state": "open", "draft": False, "labels": [],
            "base": {"ref": "main"}, "head": {"sha": SHA}}
    return {**base, **over}


def run(name: str, status: str = "completed", conclusion: str | None = "success", rid: int = 1, suite: int = 1) -> dict:
    return {"id": rid, "name": name, "status": status, "conclusion": conclusion, "check_suite": {"id": suite},
            "app": {"slug": "github-actions"}, "details_url": f"https://github.com/o/r/actions/runs/{rid}/job/1"}


def status(context: str, state: str = "success") -> dict:
    return {"context": context, "state": state}


GREEN_RUNS = [run("backend"), run("workbot"), run("web", conclusion="skipped")]
GREEN_STATUSES = [status("horizon/approval")]


def decide(**over) -> list[str]:
    args = {"pr": pr(), "check_runs": GREEN_RUNS, "statuses": GREEN_STATUSES, "required": REQUIRED, "behind_by": 0}
    return mwr.decide(**{**args, **over})


# --------------------------------------------------------------------------- the decision


def test_merges_when_everything_passed() -> None:
    assert decide() == []


@pytest.mark.parametrize(
    ("over", "reason"),
    [
        ({"pr": pr(state="closed")}, "not open"),
        ({"pr": pr(base={"ref": "release"})}, "not to main"),
        ({"pr": pr(draft=True)}, "draft"),
        ({"pr": pr(labels=[{"name": "merge:hold"}])}, "merge:hold"),
        ({"behind_by": 2}, "behind main"),
    ],
)
def test_each_unmet_condition_blocks(over: dict, reason: str) -> None:
    reasons = decide(**over)
    assert reasons and any(reason in r for r in reasons), reasons


@pytest.mark.parametrize(
    ("runs", "statuses"),
    [
        ([*GREEN_RUNS, run("integration", status="in_progress", conclusion=None, rid=2)], GREEN_STATUSES),
        ([*GREEN_RUNS, run("integration", conclusion="failure", rid=2)], GREEN_STATUSES),
        ([*GREEN_RUNS, run("integration", conclusion="cancelled", rid=2)], GREEN_STATUSES),
        (GREEN_RUNS, [status("horizon/approval", "pending")]),
        (GREEN_RUNS, [status("horizon/approval", "failure")]),
    ],
)
def test_pending_or_failed_check_blocks(runs: list[dict], statuses: list[dict]) -> None:
    reasons = decide(check_runs=runs, statuses=statuses)
    assert reasons and any("integration" in r or "horizon/approval" in r for r in reasons), reasons


def test_missing_required_check_blocks() -> None:
    reasons = decide(check_runs=[run("backend")], statuses=[])
    assert any("workbot" in r for r in reasons) and any("horizon/approval" in r for r in reasons)
    assert decide(check_runs=[], statuses=[])  # nothing ran: never merge


def test_newest_run_of_a_check_wins() -> None:
    rerun = [*GREEN_RUNS, run("backend", conclusion="failure", rid=0)]  # an older failed attempt
    assert decide(check_runs=rerun) == []
    failed_again = [*GREEN_RUNS, run("backend", conclusion="failure", rid=9)]
    assert decide(check_runs=failed_again)


def test_same_name_run_elsewhere_cannot_hide_a_failure() -> None:
    # A PR could add a workflow with a job named like a required check; it must not mask the real one.
    real_fails = [run("backend", conclusion="failure", rid=2, suite=1), run("workbot", rid=3, suite=1)]
    spoof = run("backend", rid=9, suite=2)
    assert any("backend failure" in r for r in decide(check_runs=[*real_fails, spoof]))
    real_pending = [run("backend", status="queued", conclusion=None, rid=2, suite=1), run("workbot", rid=3, suite=1)]
    assert any("backend is queued" in r for r in decide(check_runs=[*real_pending, spoof]))


def test_horizon_checks_count_only_as_statuses() -> None:
    # workbot posts horizon/* as commit statuses; a check run of that name proves nothing.
    reasons = decide(check_runs=[*GREEN_RUNS, run("horizon/approval", rid=8, suite=3)], statuses=[])
    assert "horizon/approval has not run" in reasons
    assert any("backend has not run" in r for r in decide(check_runs=[], statuses=[status("backend")]))


# --------------------------------------------------------------------------- the client


def ci_run(rid: int, conclusion: str | None = "success") -> dict:
    return {"id": rid, "conclusion": conclusion}


class FakeGitHub:
    r = "/repos/o/r"

    def __init__(self, prs: list[dict], runs: list[dict], statuses: list[dict], behind_by: int = 0,
                 workflows: dict[str, str] | None = None, ci: list[dict] | None = None) -> None:
        self.prs, self.runs, self.statuses, self.behind_by = prs, runs, statuses, behind_by
        self.workflows = workflows or {}
        self.ci = [ci_run(1)] if ci is None else ci
        self.merged: list[tuple[str, dict]] = []

    def paginate(self, path: str):
        if path.startswith(f"{self.r}/pulls?"):
            return iter(self.prs)
        if path == f"{self.r}/commits/{SHA}/check-runs":
            return iter(self.runs)
        raise AssertionError(path)

    def get(self, path: str):
        if path == f"{self.r}/commits/{SHA}/status":
            return {"statuses": self.statuses}
        if path == f"{self.r}/compare/main...{SHA}":
            return {"behind_by": self.behind_by}
        if re.fullmatch(rf"{self.r}/actions/workflows/ci\.yml/runs\?head_sha=\w{{40}}&event=pull_request", path):
            return {"workflow_runs": self.ci}
        if m := re.fullmatch(rf"{self.r}/actions/runs/(\d+)", path):
            return {"path": self.workflows.get(m.group(1), ".github/workflows/ci.yml")}
        if m := re.fullmatch(rf"{self.r}/pulls/(\d+)", path):
            return next(p for p in self.prs if p["number"] == int(m.group(1)))
        raise AssertionError(path)

    def request(self, method: str, path: str, body=None):
        assert method == "PUT"
        self.merged.append((path, body))
        return {"merged": True}


def test_merge_pins_the_checked_sha(capsys) -> None:
    gh = FakeGitHub([pr()], GREEN_RUNS, GREEN_STATUSES)
    assert mwr.run(gh, REQUIRED) == 0
    assert gh.merged == [(f"{gh.r}/pulls/7/merge",
                          {"merge_method": "squash", "sha": SHA, "commit_title": "feat(x): y (#7)"})]
    assert "#7: merged" in capsys.readouterr().out


def test_waiting_pr_is_not_merged(capsys) -> None:
    gh = FakeGitHub([pr()], GREEN_RUNS, GREEN_STATUSES, behind_by=1)
    mwr.run(gh, REQUIRED)
    assert gh.merged == [] and "#7: waiting" in capsys.readouterr().out


def test_skipped_required_jobs_merge() -> None:
    """Issue #338: `ci` skips the jobs the changes can't affect. Skipped is green."""
    runs = [run("backend", conclusion="skipped"), run("workbot")]
    gh = FakeGitHub([pr()], runs, GREEN_STATUSES)
    mwr.run(gh, REQUIRED)
    assert gh.merged


@pytest.mark.parametrize("ci", [[ci_run(1), ci_run(2, None)], [ci_run(2, "cancelled")], []])
def test_waits_until_the_newest_ci_run_passed(ci: list[dict], capsys) -> None:
    """A job with `needs` has no check run before those finish: every check so far can be green too early.
    A run cancelled in between marks the rest as skipped, which is green."""
    gh = FakeGitHub([pr()], GREEN_RUNS, GREEN_STATUSES, ci=ci)
    mwr.run(gh, REQUIRED)
    assert gh.merged == [] and "ci has not passed" in capsys.readouterr().out


def test_an_older_unfinished_ci_run_does_not_hold_the_pr() -> None:
    gh = FakeGitHub([pr()], GREEN_RUNS, GREEN_STATUSES, ci=[ci_run(1, None), ci_run(2)])
    mwr.run(gh, REQUIRED)
    assert gh.merged


def test_dry_run_merges_nothing() -> None:
    gh = FakeGitHub([pr()], GREEN_RUNS, GREEN_STATUSES)
    mwr.run(gh, REQUIRED, dry_run=True)
    assert gh.merged == []


def test_one_pr_only() -> None:
    other = pr(number=8, head={"sha": "b" * 40})
    gh = FakeGitHub([pr(), other], GREEN_RUNS, GREEN_STATUSES)
    mwr.run(gh, REQUIRED, number=7)
    assert [p for p, _ in gh.merged] == [f"{gh.r}/pulls/7/merge"]


def test_one_pr_is_still_judged() -> None:
    gh = FakeGitHub([pr(draft=True)], GREEN_RUNS, GREEN_STATUSES)
    mwr.run(gh, REQUIRED, number=7)
    assert gh.merged == []


def test_own_check_run_is_ignored() -> None:
    own = {**run(mwr.OWN_JOB, status="in_progress", conclusion=None, rid=5)}
    gh = FakeGitHub([pr()], [*GREEN_RUNS, own], GREEN_STATUSES, workflows={"5": mwr.OWN_WORKFLOW})
    mwr.run(gh, REQUIRED)
    assert gh.merged  # its own run, still in progress, doesn't hold the PR
    other = {**run(mwr.OWN_JOB, status="in_progress", conclusion=None, rid=6)}  # same name, other workflow
    gh = FakeGitHub([pr()], [*GREEN_RUNS, other], GREEN_STATUSES)
    mwr.run(gh, REQUIRED)
    assert gh.merged == []


def test_refused_merge_is_reported_not_raised(capsys) -> None:
    class Refusing(FakeGitHub):
        def request(self, method, path, body=None):
            raise mwr.GitHubError(409, "Head branch was modified")

    assert mwr.run(Refusing([pr()], GREEN_RUNS, GREEN_STATUSES), REQUIRED) == 0
    assert "Head branch was modified" in capsys.readouterr().out


def test_required_checks_come_from_the_ruleset() -> None:
    required = mwr.required_contexts()
    assert {"backend", "workbot", "docs", "infra", "secrets", "preview",
            "horizon/dependencies", "horizon/approval"} <= set(required)


# --------------------------------------------------------------------------- workflow, docs, labels


def test_workflow_uses_app_token() -> None:
    wf = WORKFLOW.read_text(encoding="utf-8")
    assert "uses: actions/create-github-app-token@" in wf
    assert "app-id: ${{ vars.MERGE_APP_ID }}" in wf and "private-key: ${{ secrets.MERGE_APP_PRIVATE_KEY }}" in wf
    assert "GH_TOKEN: ${{ steps.token.outputs.token }}" in wf and "GITHUB_TOKEN:" not in wf
    scopes = dict(re.findall(r"^\s+permission-([\w-]+): (\w+)$", wf, re.M))
    # issues: write lets GitHub close the PR's linked issues on an App merge (ADR-0019, #245).
    assert scopes == {"contents": "write", "pull-requests": "write", "workflows": "write",
                      "issues": "write", "checks": "read", "statuses": "read", "actions": "read"}
    assert "python tools/governance/merge_when_ready.py" in wf
    assert re.search(r"^permissions:\n  contents: read\n\n", wf, re.M)  # GITHUB_TOKEN can't merge


def test_workflow_triggers() -> None:
    wf = WORKFLOW.read_text(encoding="utf-8")
    # Whichever finishes last wakes it: a pull request once waited for the sweep because `quickstart` ended after `ci`.
    assert re.search(r"^  workflow_run:\n    workflows: \[ci, quickstart, CodeQL, workbot\](?: +#.*)?\n    types: \[completed\]\n", wf, re.M)
    assert re.search(r"^  schedule:\n    - cron: ", wf, re.M)
    assert re.search(r"^  pull_request_target:\n", wf, re.M) and re.search(r"^  workflow_dispatch:", wf, re.M)
    assert not re.search(r"^  (check_suite|status):", wf, re.M)  # never fire for Actions checks / GITHUB_TOKEN statuses


def test_a_run_starts_only_when_a_pull_request_may_have_turned_green() -> None:
    """A run costs a minute, a skipped job nothing. What the condition leaves out must be unable to turn one green."""
    wf = WORKFLOW.read_text(encoding="utf-8")
    condition = " ".join(re.search(r"^  merge:\n(?:    #.*\n)*    if: >-\n((?:      .+\n)+)", wf, re.M).group(1).split())
    assert condition.startswith(
        "github.event_name != 'workflow_run' || github.event.workflow_run.conclusion == 'success' && "
        "github.event.workflow_run.event != 'push' && "
    )
    left_out = re.findall(r"!startsWith\(github\.event\.workflow_run\.display_title, '([\w ]+):'\)", condition)
    # Not `opened` or `synchronize`: on a documentation change `ci` can end before workbot posts its statuses.
    assert set(left_out) == {"pull_request_target closed", "issues opened", "issues assigned", "issues unassigned"}
    workbot = (ROOT / ".github" / "workflows" / "workbot.yml").read_text(encoding="utf-8")
    assert '\nrun-name: "${{ github.event_name }} ${{ github.event.action }}: ' in workbot
    for event, action in (name.split() for name in left_out):
        assert re.search(rf"^  {event}:\n    types: \[.*\b{action}\b", workbot, re.M), f"workbot has no {event} {action}"


def test_workflow_skips_without_app() -> None:
    wf = WORKFLOW.read_text(encoding="utf-8")
    assert '"$GITHUB_STEP_SUMMARY"' in wf and "::notice" in wf
    assert wf.count("if: steps.app.outputs.ready == 'true'") >= 4  # token, checkout, python, merge
    assert "continue-on-error" not in wf


def test_workflow_never_runs_pr_code() -> None:
    wf = WORKFLOW.read_text(encoding="utf-8")
    assert "ref: ${{ github.event.repository.default_branch }}" in wf
    assert "persist-credentials: false" in wf
    assert "github.event.pull_request.head" not in wf and "github.head_ref" not in wf


def test_adr_accepted_and_merges_on_green() -> None:
    adr = (ROOT / "docs" / "02-adr" / "0019-merge-when-ready-workflow.md").read_text(encoding="utf-8")
    assert re.search(r"\| \*\*Status\*\* \| Accepted \|", adr)
    assert "merge:hold" in adr and "plan:approved" in adr
    assert "approved the **head commit**" not in adr  # no review approval required any more
    index = (ROOT / "docs" / "02-adr" / "README.md").read_text(encoding="utf-8")
    assert re.search(r"\| \[0019\]\(0019-merge-when-ready-workflow\.md\) \| [^|]+ \| Accepted \|", index)


def test_docs_say_green_prs_merge() -> None:
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    rule6 = next(line for line in agents.splitlines() if line.startswith("6. "))
    assert "merge-when-ready" in rule6 and "merge:hold" in rule6
    contributing = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    assert "merge-when-ready" in contributing and "merge:hold" in contributing
    ai = (ROOT / "docs" / "03-engineering" / "ai-workflow.md").read_text(encoding="utf-8")
    assert "merge-when-ready" in ai and "Operator merges" not in ai
    wm = (ROOT / "docs" / "03-engineering" / "work-management.md").read_text(encoding="utf-8")
    assert "MERGE_APP_ID" in wm and "MERGE_APP_PRIVATE_KEY" in wm and "merge:hold" in wm


def test_ruleset_requires_no_review() -> None:
    import json

    ruleset = json.loads((ROOT / ".github" / "governance" / "rulesets" / "main.json").read_text(encoding="utf-8"))
    review = next(r["parameters"] for r in ruleset["rules"] if r["type"] == "pull_request")
    assert review["required_approving_review_count"] == 0  # ADR-0019: green is enough
    assert not review["require_code_owner_review"] and not review["require_last_push_approval"]
    assert review["allowed_merge_methods"] == ["squash"]


def test_merge_hold_label_declared() -> None:
    labels = (ROOT / ".github" / "governance" / "governance.toml").read_text(encoding="utf-8")
    assert re.search(r'^"merge:hold" = \["[0-9a-f]{6}", "[^"]+"\]', labels, re.M)
