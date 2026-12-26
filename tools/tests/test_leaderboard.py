"""Contributor leaderboard (issue #177).

Scoring runs on fixture issues and contribution details (fixtures/leaderboard/), never the network.
Standard library and pytest only, so the CI `workbot` job runs them without installing the backend.
"""

from __future__ import annotations

import json
import re
import sys
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools" / "governance"))

import leaderboard as lb  # noqa: E402
import roadmap_progress as rp  # noqa: E402
from _common import workbot  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "leaderboard"
AS_OF = "2026-12-11T06:00:00Z"  # the 30-day window starts 2026-11-11T06:00:00Z
STATUS_DIR = ROOT / "docs" / "status"
CFG = workbot.Config.load()


def issues() -> list[dict]:
    return json.loads((FIXTURES / "issues.json").read_text(encoding="utf-8"))


def contributions() -> dict:
    return lb.load_contributions(FIXTURES / "contributions.json")


def board() -> dict:
    c = contributions()
    return lb.contributors(issues(), c["details"], c["prs"], CFG, as_of=AS_OF)


def rows(window: str) -> dict[str, dict]:
    return {r["login"]: r for r in board()[window]}


# --------------------------------------------------------------------------- scoring


def test_score_weights_verified_items_by_tier() -> None:
    r = rows("all_time")
    # alice: #10 Tier 3, #11 Tier 1, #14 Tier 1. bob: #12 Tier 3, #13 Tier 2.
    assert r["alice"]["score"] == 5 and r["alice"]["items"] == 3
    assert r["alice"]["by_tier"] == [2, 0, 1]
    assert r["bob"]["score"] == 5 and r["bob"]["items"] == 2 and r["bob"]["by_tier"] == [0, 1, 1]


def test_ties_break_on_items_then_login() -> None:
    assert [r["login"] for r in board()["all_time"]] == ["alice", "bob"]  # both score 5; alice has 3 items


def test_owner_from_latest_claim_card() -> None:
    # #10 has a released card for bob, then a forged card written by a person, then workbot's card for alice.
    details = contributions()["details"]
    assert lb.owner_of(details[10]) == "alice"


def test_owner_falls_back_to_pr_author() -> None:
    assert lb.owner_of(contributions()["details"][13]) == "bob"  # no claim card: the merged PR's author
    assert lb.owner_of({"comments": [], "prs": [{"merged": False, "author": "x", "paths": []}]}) is None


@pytest.mark.parametrize(
    ("number", "area", "tier"),
    [
        (10, "platform", 3),  # tools/ is a Tier 3 path
        (11, "platform", 1),  # only the merged PR counts: tests are Tier 1, the unmerged PR's tools/ change is not
        (12, "infra", 3),  # area:infra is Tier 3 whatever the paths
        (13, "data", 2),  # a module's api.py is not internal: Tier 2
        (14, "product", 1),  # no PR (acceptance evidence): the area rule alone
    ],
)
def test_tier_matches_approval_rule(number: int, area: str, tier: int) -> None:
    assert lb.tier_of(contributions()["details"][number], area, CFG) == tier


def test_tier_uses_workbot_rule() -> None:
    # Same formula as horizon/approval: max(change_tier(paths), 3 if area in tier3_areas else 1).
    paths = ["backend/src/horizon/core/x.py"]
    assert lb.tier_of({"comments": [], "prs": [{"merged": True, "author": "a", "paths": paths}]}, "platform", CFG) == (
        max(workbot.change_tier(set(paths), CFG)[0], 1)
    )


def test_prs_and_reviews_listed_not_scored() -> None:
    r = rows("all_time")
    assert (r["alice"]["merged_prs"], r["alice"]["reviews"]) == (2, 1)  # #100, #102; reviewed #103
    assert (r["bob"]["merged_prs"], r["bob"]["reviews"]) == (2, 1)  # #103, #104; reviewed #100 twice = 1 PR
    c = contributions()
    no_prs = lb.contributors(issues(), c["details"], [], CFG, as_of=AS_OF)
    assert {x["login"]: x["score"] for x in no_prs["all_time"]} == {x["login"]: x["score"] for x in board()["all_time"]}


def test_unverified_open_and_not_planned_skipped() -> None:
    counted = {i["number"] for i in lb.verified_items(issues(), contributions()["details"], CFG)}
    assert counted == {10, 11, 12, 13, 14}  # 15 unverified, 16 not planned, 17 open, 18 owned by a bot


def test_reviewer_with_no_items_still_listed() -> None:
    c = contributions()
    prs = c["prs"] + [{"number": 106, "author": "alice", "merged_at": "2026-12-10T00:00:00Z",
                       "reviews": [{"author": "dave", "submitted_at": "2026-12-10T00:00:00Z", "state": "APPROVED"}]}]
    dave = {r["login"]: r for r in lb.contributors(issues(), c["details"], prs, CFG, as_of=AS_OF)["all_time"]}["dave"]
    assert dave == {"login": "dave", "score": 0, "items": 0, "by_tier": [0, 0, 0], "merged_prs": 0, "reviews": 1}


def test_thirty_day_window() -> None:
    r = rows("last_30_days")
    # alice: #10, #11 in the window (#14 closed 2026-11-01 is not); PRs #100, #102; her review of #103 is old.
    assert (r["alice"]["score"], r["alice"]["items"], r["alice"]["merged_prs"], r["alice"]["reviews"]) == (4, 2, 2, 0)
    # bob: #13 in the window (#12 is old); PR #104; his review of #100 counts.
    assert (r["bob"]["score"], r["bob"]["items"], r["bob"]["merged_prs"], r["bob"]["reviews"]) == (2, 1, 1, 1)
    assert board()["window_days"] == 30


def test_bots_excluded() -> None:
    logins = {r["login"] for w in ("all_time", "last_30_days") for r in board()[w]}
    assert logins == {"alice", "bob"}  # dependabot[bot] owns #18, renovate[bot] merged #105, github-actions reviewed
    for bot in ("github-actions", "github-actions[bot]", "dependabot[bot]", "renovate[bot]", "dependabot"):
        assert lb.is_bot(bot)
    assert not lb.is_bot("alice")


def test_rows_hold_only_login_and_numbers() -> None:
    for w in ("all_time", "last_30_days"):
        for r in board()[w]:
            assert set(r) == {"login", "score", "items", "by_tier", "merged_prs", "reviews"}
            assert all(isinstance(v, int) for k, v in r.items() if k not in ("login", "by_tier"))
            assert "@" not in r["login"]


# --------------------------------------------------------------------------- views


def test_markdown_tables() -> None:
    data = {"as_of": AS_OF, "repository": "owner/repo", "contributors": board()}
    md = lb.render_markdown(data)
    assert md.startswith("# Contributor Leaderboard\n")
    assert "## All time" in md and "## Last 30 days" in md
    assert "| 1 | [@alice](https://github.com/alice) | 5 | 3 | 2 / 0 / 1 | 2 | 1 |" in md
    assert "| 2 | [@bob](https://github.com/bob) | 2 | 1 | 0 / 1 / 0 | 1 | 1 |" in md


def test_markdown_handles_no_contributors() -> None:
    md = lb.render_markdown({"as_of": AS_OF, "repository": "owner/repo",
                             "contributors": {"window_days": 30, "all_time": [], "last_30_days": []}})
    assert md.count("No verified work items yet.") == 2


def test_page_has_leaderboard_section() -> None:
    page = (STATUS_DIR / "index.html").read_text(encoding="utf-8")
    assert 'id="leaderboard"' in page and "data.contributors" in page
    assert "leaderboard.md" in page
    # One table per window, an empty state, and the section hidden when the data has no contributors.
    assert '["all_time", "All time"]' in page and '["last_30_days", "Last "' in page
    assert '"No verified work items yet."' in page
    assert 'getElementById("leaderboard").hidden = true' in page


def test_committed_leaderboard_matches_data() -> None:
    data = json.loads((STATUS_DIR / "roadmap-progress.json").read_text(encoding="utf-8"))
    assert (STATUS_DIR / "leaderboard.md").read_text(encoding="utf-8") == lb.render_markdown(data)


# --------------------------------------------------------------------------- collection and entry point


class FakeGitHub:
    """Answers the leaderboard's GraphQL queries from the fixtures, in GitHub's response shape."""

    r = "/repos/owner/repo"
    repo = "owner/repo"
    owner, name = "owner", "repo"

    def __init__(self) -> None:
        self.c = contributions()
        self.queries: list[str] = []

    def graphql(self, query: str, **v):
        self.queries.append(query)
        if "closedByPullRequestsReferences" in query:
            d = self.c["details"][v["i"]]
            return {"repository": {"issue": {
                "comments": {"nodes": [{"author": {"login": c["author"]}, "body": c["body"]} for c in d["comments"]]},
                "closedByPullRequestsReferences": {"nodes": [
                    {"number": p["number"], "merged": p["merged"], "author": {"login": p["author"]},
                     "files": {"pageInfo": {"hasNextPage": False}, "nodes": [{"path": x} for x in p["paths"]]}}
                    for p in d["prs"]]}}}}
        return {"repository": {"pullRequests": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [
            {"number": p["number"], "author": {"login": p["author"]}, "mergedAt": p["merged_at"],
             "reviews": {"nodes": [{"author": {"login": x["author"]}, "submittedAt": x["submitted_at"],
                                    "state": x["state"]} for x in p["reviews"]]}}
            for p in self.c["prs"]]}}}

    def paginate(self, path: str):
        raise AssertionError(f"unexpected REST call: {path}")


def test_collect_normalises_github_responses() -> None:
    gh = FakeGitHub()
    details, prs = lb.collect(gh, issues())
    assert set(details) == {10, 11, 12, 13, 14, 18}  # only verified, completed issues are looked up
    assert details == {n: contributions()["details"][n] for n in details}
    assert prs == contributions()["prs"]


def test_progress_main_writes_leaderboard(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text((STATUS_DIR / "index.html").read_text(encoding="utf-8"), encoding="utf-8")
    code = rp.main([
        "--roadmap", str(Path(__file__).parent / "fixtures" / "roadmap_progress"),
        "--issues", str(FIXTURES / "issues.json"),
        "--contributions", str(FIXTURES / "contributions.json"),
        "--out", str(tmp_path), "--repo", "owner/repo", "--as-of", AS_OF,
    ])
    assert code == 0
    data = json.loads((tmp_path / "roadmap-progress.json").read_text(encoding="utf-8"))
    assert data["schema"] == 3 and data["contributors"] == board()
    assert (tmp_path / "leaderboard.md").read_text(encoding="utf-8") == lb.render_markdown(data)
    found = re.search(r'id="roadmap-data">(.*?)</script>', (tmp_path / "index.html").read_text(encoding="utf-8"), re.S)
    assert found and json.loads(found.group(1))["contributors"] == board()


def test_dismissed_reviews_not_counted() -> None:
    c = contributions()
    prs = [{"number": 107, "author": "alice", "merged_at": "2026-12-10T00:00:00Z",
            "reviews": [{"author": "erin", "submitted_at": "2026-12-10T00:00:00Z", "state": "DISMISSED"}]}]
    logins = {r["login"] for r in lb.contributors(issues(), c["details"], prs, CFG, as_of=AS_OF)["all_time"]}
    assert "erin" not in logins


def test_warns_when_a_connection_is_truncated(capsys: pytest.CaptureFixture[str]) -> None:
    lb._warn_if_full({"pageInfo": {"hasPreviousPage": True}}, "hasPreviousPage", "#1 comments")
    lb._warn_if_full({"pageInfo": {"hasNextPage": False}}, "hasNextPage", "PR #2 reviews")
    err = capsys.readouterr().err
    assert "#1 comments has more than one page" in err and "PR #2" not in err


def test_no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_a, **_k):
        raise AssertionError("network access in a test")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    board()
    lb.collect(FakeGitHub(), issues())
