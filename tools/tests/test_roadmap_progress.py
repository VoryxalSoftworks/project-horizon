"""Roadmap progress report and dashboard (issue #176).

Counting rules run on fixture roadmap and issue data (fixtures/roadmap_progress/), never the network.
Standard library and pytest only, so the CI `workbot` job runs them without installing the backend.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools" / "governance"))

import activity  # noqa: E402
import leaderboard  # noqa: E402
import roadmap_progress as rp  # noqa: E402
import sync_roadmap  # noqa: E402
from _common import workbot  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "roadmap_progress"
AS_OF = "2026-12-11T06:00:00Z"
STATUS_DIR = ROOT / "docs" / "status"
WORKFLOW = ROOT / ".github" / "workflows" / "roadmap-progress.yml"


def fixture_issues() -> list[dict]:
    return json.loads((FIXTURES / "issues.json").read_text(encoding="utf-8"))


def fixture_data(as_of: str = AS_OF) -> dict:
    phases, milestones, items = sync_roadmap.load(FIXTURES)
    by_key = rp.index_issues(fixture_issues())
    data = rp.build(phases, milestones, items, by_key, repository="owner/repo", as_of=as_of)
    # No contribution details offline: verified items have no owner, so the leaderboard is empty.
    data["contributors"] = leaderboard.contributors(fixture_issues(), {}, [], workbot.Config.load(), as_of=as_of)
    data["activity"] = activity.calendar({"prs": [], "main": []}, [], as_of=as_of)
    return data


class FakeGitHub:
    """Stands in for workbot.GitHub: serves the fixture issues, records the paths asked for."""

    r = "/repos/owner/repo"
    repo = "owner/repo"

    def __init__(self) -> None:
        self.paths: list[str] = []

    def paginate(self, path: str):
        self.paths.append(path)
        yield from fixture_issues()


# --------------------------------------------------------------------------- counting rules


@pytest.mark.parametrize(
    ("key", "bucket"),
    [
        ("p0-done", "done"),  # closed with evidence:verified
        ("p0-closed-unverified", "in_review"),  # closed, evidence not verified yet (workbot reopens it)
        ("p0-review", "in_review"),
        ("p0-progress", "in_progress"),
        ("p0-claimed", "in_progress"),
        ("p0-ready", "ready"),
        ("p0-blocked", "blocked"),
        ("p0-dropped", "not_planned"),  # closed as not planned: out of the total
        ("p0-no-issue", "untracked"),  # in the backlog, no issue yet
        ("p0-no-label", "untracked"),  # open, no status label
    ],
)
def test_counting_rules(key: str, bucket: str) -> None:
    items = {it["key"]: it for it in fixture_data()["items"]}
    assert items[key]["bucket"] == bucket


def test_done_requires_closed_and_verified() -> None:
    open_but_labelled = {"state": "open", "state_reason": None, "labels": [{"name": "evidence:verified"}]}
    assert rp.bucket_of(open_but_labelled) != "done"
    closed = {"state": "closed", "state_reason": "completed", "labels": [{"name": "evidence:verified"}]}
    assert rp.bucket_of(closed) == "done"


def test_rollup_phase_and_milestone() -> None:
    data = fixture_data()
    phase0, phase1 = data["phases"]
    m0a, m0b = phase0["milestones"]
    assert m0a["counts"] == {
        "done": 1,
        "in_review": 2,
        "in_progress": 2,
        "ready": 0,
        "blocked": 0,
        "untracked": 0,
        "total": 5,
        "percent": 20.0,
    }
    # p0-dropped is not planned: it is not in the total
    assert m0b["counts"] == {
        "done": 0,
        "in_review": 0,
        "in_progress": 0,
        "ready": 1,
        "blocked": 1,
        "untracked": 2,
        "total": 4,
        "percent": 0.0,
    }
    assert phase0["counts"]["total"] == 9 and phase0["counts"]["percent"] == pytest.approx(11.1)
    assert phase1["milestones"][0]["counts"]["total"] == 0
    assert phase1["counts"]["percent"] == 0.0
    assert data["totals"] == phase0["counts"]
    assert [x["key"] for x in data["not_planned"]] == ["p0-dropped"]


def test_buckets_add_up_to_total() -> None:
    data = fixture_data()
    for phase in data["phases"]:
        for counts in [phase["counts"]] + [m["counts"] for m in phase["milestones"]]:
            assert sum(counts[b] for b in rp.BUCKETS) == counts["total"]


# --------------------------------------------------------------------------- collecting


def test_collect_maps_issues_by_marker() -> None:
    gh = FakeGitHub()
    by_key = rp.index_issues(rp.collect(gh))
    assert gh.paths == [f"{gh.r}/issues?state=all&labels=kind:work"]
    # pull requests and issues without a marker are ignored
    assert by_key["p0-ready"]["number"] == 6
    assert len(by_key) == 9
    items = {it["key"]: it for it in fixture_data()["items"]}
    assert items["p0-done"]["number"] == 1 and items["p0-no-issue"]["number"] is None


def test_duplicate_marker_prefers_open_then_newest(capsys: pytest.CaptureFixture[str]) -> None:
    def issue(number: int, state: str) -> dict:
        return {"number": number, "state": state, "labels": [], "body": "<!-- roadmap:p0-x -->"}

    assert rp.index_issues([issue(30, "closed"), issue(20, "open")])["p0-x"]["number"] == 20
    assert rp.index_issues([issue(20, "closed"), issue(30, "closed")])["p0-x"]["number"] == 30
    assert "p0-x is on #20 and #30" in capsys.readouterr().err


def test_writes_single_data_file(tmp_path: Path) -> None:
    out = tmp_path / "status"
    out.mkdir()
    (out / "index.html").write_text((STATUS_DIR / "index.html").read_text(encoding="utf-8"), encoding="utf-8")
    rp.write(out, fixture_data())
    assert sorted(p.name for p in out.iterdir()) == [
        "index.html", "leaderboard.md", "roadmap-progress.json", "roadmap-progress.md"
    ]
    assert [p.name for p in out.glob("*.json")] == ["roadmap-progress.json"]
    assert json.loads((out / "roadmap-progress.json").read_text(encoding="utf-8")) == fixture_data()


def test_unchanged_data_keeps_previous_as_of(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text((STATUS_DIR / "index.html").read_text(encoding="utf-8"), encoding="utf-8")
    rp.write(tmp_path, fixture_data())
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    rp.write(tmp_path, fixture_data(as_of="2026-12-11T18:00:00Z"))
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before
    rp.write(tmp_path, fixture_data(as_of="2026-12-12T06:00:00Z"))  # the calendar's window moved a day
    assert json.loads((tmp_path / "roadmap-progress.json").read_text(encoding="utf-8"))["as_of"].startswith("2026-12-12")


def test_main_offline_from_files(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text((STATUS_DIR / "index.html").read_text(encoding="utf-8"), encoding="utf-8")
    code = rp.main(
        [
            "--roadmap",
            str(FIXTURES),
            "--issues",
            str(FIXTURES / "issues.json"),
            "--out",
            str(tmp_path),
            "--repo",
            "owner/repo",
            "--as-of",
            AS_OF,
        ]
    )
    assert code == 0
    assert json.loads((tmp_path / "roadmap-progress.json").read_text(encoding="utf-8")) == fixture_data()


# --------------------------------------------------------------------------- views


def test_markdown_matches_data() -> None:
    data = fixture_data()
    md = rp.render_markdown(data)
    assert md.startswith("# Roadmap Progress\n")
    assert "| **Last reviewed** |" in md  # docs metadata table (docs/CLAUDE.md)
    for header in ("Done", "In review", "In progress", "Ready", "Blocked", "% complete"):
        assert header in md
    for phase in data["phases"]:
        assert phase["title"] in md
        for m in phase["milestones"]:
            c = m["counts"]
            row = (
                f"| {m['title']} | {c['done']} | {c['in_review']} | {c['in_progress']} | {c['ready']} "
                f"| {c['blocked']} | {c['total']} | {c['percent']:.1f} % |"
            )
            assert row in md
    assert "Untracked" in md and "Not planned" in md and "#8" in md


def test_markdown_hides_untracked_when_zero() -> None:
    data = fixture_data()
    data["items"] = [it for it in data["items"] if it["bucket"] != "untracked"]
    for counts in [data["totals"]] + [p["counts"] for p in data["phases"]]:
        counts["untracked"] = 0
    assert "Untracked" not in rp.render_markdown(data)


def test_dashboard_embeds_same_json() -> None:
    data = fixture_data()
    html = rp.embed((STATUS_DIR / "index.html").read_text(encoding="utf-8"), data)
    found = re.search(r'<script type="application/json" id="roadmap-data">(.*?)</script>', html, re.S)
    assert found and json.loads(found.group(1)) == data
    assert rp.embed(html, data) == html  # idempotent


def test_dashboard_escapes_markup_in_data() -> None:
    data = fixture_data()
    data["items"][0]["title"] = "</script><script>alert(1)</script>"
    html = rp.embed((STATUS_DIR / "index.html").read_text(encoding="utf-8"), data)
    found = re.search(r'<script type="application/json" id="roadmap-data">(.*?)</script>', html, re.S)
    assert found and json.loads(found.group(1)) == data


def test_dashboard_has_a_bar_per_phase_and_milestone() -> None:
    page = (STATUS_DIR / "index.html").read_text(encoding="utf-8")
    # bar() builds an ARIA progressbar; it is called for the total, each phase and each milestone.
    assert 'role: "progressbar"' in page
    assert "bar(p.counts" in page and "bar(m.counts" in page and "data.phases.forEach" in page


def test_dashboard_has_no_external_references() -> None:
    # Links to issues are fine; nothing is loaded or requested when the page opens.
    page = (STATUS_DIR / "index.html").read_text(encoding="utf-8")
    for call in ("fetch(", "XMLHttpRequest", "import(", "<link", "src", "@import", "url(", "<iframe", "<img", "<form"):
        assert call not in page, call


def test_data_file_carries_contributors() -> None:
    data = json.loads((STATUS_DIR / "roadmap-progress.json").read_text(encoding="utf-8"))
    assert data["schema"] == 3
    assert set(data["contributors"]) == {"window_days", "all_time", "last_30_days"}
    assert data["contributors"]["window_days"] == 30


def test_committed_files_are_consistent() -> None:
    data = json.loads((STATUS_DIR / "roadmap-progress.json").read_text(encoding="utf-8"))
    assert data["schema"] == 3
    assert (STATUS_DIR / "roadmap-progress.md").read_text(encoding="utf-8") == rp.render_markdown(data)
    page = (STATUS_DIR / "index.html").read_text(encoding="utf-8")
    assert rp.embed(page, data) == page


# --------------------------------------------------------------------------- workflow and docs


def workflow_jobs() -> dict[str, str]:
    """The workflow's jobs, each as its block of text, keyed by job id."""
    jobs = WORKFLOW.read_text(encoding="utf-8").split("\njobs:\n", 1)[1]
    return {m.group(1): m.group(0) for m in re.finditer(r"^  ([\w-]+):\n(?:(?:    .*)?\n)*", jobs, re.M)}


def test_workflow_triggers() -> None:
    wf = WORKFLOW.read_text(encoding="utf-8")
    assert re.search(r"^  push:\n    branches: \[main\]\n", wf, re.M)  # every merge to main
    assert re.search(r"^  schedule:\n    - cron: \"\d+ \d+ \* \* \*\"", wf, re.M)  # daily
    assert re.search(r"^  workflow_dispatch:", wf, re.M)
    assert not re.search(r"^  pull_request", wf, re.M)


def test_workflow_deploys_to_pages() -> None:
    jobs = workflow_jobs()
    build, deploy = jobs["build"], jobs["deploy"]
    assert "python tools/governance/roadmap_progress.py" in build
    assert "uses: actions/upload-pages-artifact@" in build and "path: docs" in build
    assert "needs: build" in deploy and "uses: actions/deploy-pages@" in deploy
    assert re.search(r"environment:\n\s+name: github-pages\n", deploy)
    assert re.search(r"permissions:\n\s+pages: write\n\s+id-token: write\n", deploy)


def test_workflow_commits_nothing() -> None:
    wf = WORKFLOW.read_text(encoding="utf-8")
    for command in ("git commit", "git push", "gh pr ", "git switch"):
        assert command not in wf, command
    assert not re.search(r"^\s+(contents|pull-requests|issues): write", wf, re.M)
    assert re.search(r"^permissions:\n  contents: read\n", wf, re.M)


def test_deploy_skipped_without_pages() -> None:
    jobs = workflow_jobs()
    build, deploy = jobs["build"], jobs["deploy"]
    # The build asks whether Pages is on and sourced from Actions; otherwise it says so and uploads nothing.
    assert "repos/$GITHUB_REPOSITORY/pages" in build and "build_type" in build
    assert re.search(r"permissions:\n(?:\s+[\w-]+: read\n)*\s+pages: read\n", build)  # without it the check reads 404
    assert '"$GITHUB_REF" != "refs/heads/main"' in build  # the github-pages environment only takes main
    assert '"$GITHUB_STEP_SUMMARY"' in build and "::notice" in build
    assert re.search(r"outputs:\n\s+pages: \$\{\{ steps\.pages\.outputs\.enabled \}\}", build)
    assert "if: steps.pages.outputs.enabled == 'true'" in build
    assert "if: needs.build.outputs.pages == 'true'" in deploy  # skipped, not failed
    assert "continue-on-error" not in build + deploy


def test_pages_step_documented() -> None:
    doc = (ROOT / "docs" / "03-engineering" / "work-management.md").read_text(encoding="utf-8")
    section = doc.split("## 10. Roadmap progress", 1)[1]
    assert "*Source*: **GitHub Actions**" in section  # the Pages source
    assert "every push to `main`" in section and "daily" in section  # when the site refreshes
    assert "### Operator steps" in section
    assert "paid plan" in section and "public unless the plan is Enterprise" in section
    assert "bot/roadmap-progress" in section  # what to clean up from the old PR flow
    assert "Deploy from a branch" not in section
    assert (ROOT / "docs" / ".nojekyll").exists()
