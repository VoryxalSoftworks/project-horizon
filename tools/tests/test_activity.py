"""Contribution calendar data (issue #453).

The counting rules run on hand-written activity, never the network.
Standard library and pytest only, so the CI `workbot` job runs them without installing the backend.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools" / "governance"))

import activity  # noqa: E402
import roadmap_progress as rp  # noqa: E402

AS_OF = "2026-12-11T06:00:00Z"  # 03:00 on 11 December in Brasília: the window is 12 November to 11 December
STATUS_DIR = ROOT / "docs" / "status"


def commit(oid: str, at: str = "2026-12-10T12:00:00Z", title: str = "", login: str | None = None, parents: int = 1) -> dict:
    return {"oid": oid, "title": title or oid, "authored_at": at, "author": login or "", "parents": parents}


def pull(number: int, author: str = "alice", commits: tuple = (), **over) -> dict:
    return {"number": number, "author": author, "created_at": "2026-12-10T12:00:00Z", "merged_at": None,
            "merge_oid": None, "reviews": [], "commits": list(commits), **over}


def review(author: str, at: str = "2026-12-10T12:00:00Z", state: str = "APPROVED") -> dict:
    return {"author": author, "submitted_at": at, "state": state}


def days(prs: list[dict] = (), main: list[dict] = (), items: list[dict] = ()) -> dict[str, dict]:
    data = activity.calendar({"prs": list(prs), "main": list(main)}, list(items), as_of=AS_OF)
    return {d["date"]: d["people"] for d in data["days"]}


def commits_of(login: str, **kw) -> int:
    return sum(p.get(login, {}).get("commits", 0) for p in days(**kw).values())


# --------------------------------------------------------------------------- the window


def test_window_is_thirty_days_ending_today_in_brasilia() -> None:
    dates = list(days())
    assert (len(dates), dates[0], dates[-1]) == (30, "2026-11-12", "2026-12-11")
    assert dates == sorted(dates)
    late = activity.calendar({"prs": [], "main": []}, [], as_of="2026-12-11T02:59:00Z")
    assert late["days"][-1]["date"] == "2026-12-10"  # still the 10th in Brasília


def test_days_split_at_brasilia_midnight() -> None:
    d = days([pull(1, commits=(commit("a", "2026-12-10T02:59:59Z"), commit("b", "2026-12-10T03:00:00Z")))])
    assert d["2026-12-09"]["alice"]["commits"] == 1
    assert d["2026-12-10"]["alice"]["commits"] == 1


def test_activity_outside_the_window_is_dropped() -> None:
    old = "2026-11-12T02:59:59Z"  # 11 November in Brasília
    pr = pull(1, commits=(commit("a", old),), created_at=old, merged_at=old, reviews=[review("bob", old)])
    assert not any(days([pr], items=[{"owner": "alice", "closed_at": old}]).values())


# --------------------------------------------------------------------------- commits


def test_merge_commits_are_not_counted() -> None:
    assert commits_of("alice", prs=[pull(1, commits=(commit("a"), commit("m", parents=2)))]) == 1


def test_squash_commit_on_main_is_not_counted_again() -> None:
    pr = pull(1, commits=(commit("a"), commit("b")), merge_oid="squash")
    main = [commit("squash", login="alice"), commit("direct", login="alice")]
    assert commits_of("alice", prs=[pr], main=main) == 3  # a, b, and the commit pushed straight to main


def test_squash_commit_inside_a_stacked_pull_request_is_not_counted() -> None:
    first = pull(1, commits=(commit("a"),), merge_oid="squash")
    stacked = pull(2, commits=(commit("squash", login="alice"), commit("b")))  # its branch took in main
    assert commits_of("alice", prs=[first, stacked]) == 2


def test_commit_in_two_pull_requests_counts_once_for_the_first() -> None:
    stacked = [pull(2, "bob", (commit("a"), commit("b"))), pull(1, "alice", (commit("a"),))]
    assert (commits_of("alice", prs=stacked), commits_of("bob", prs=stacked)) == (1, 1)


def test_rebased_copy_counts_once() -> None:
    copies = [pull(1, commits=(commit("a", title="feat: x"),)), pull(2, commits=(commit("z", title="feat: x"),))]
    assert commits_of("alice", prs=copies) == 1  # same author time and title, other sha


def test_credit_goes_to_the_linked_login_else_the_pull_request_author() -> None:
    pr = pull(1, "alice", (commit("a"), commit("b", login="bob")))
    assert (commits_of("alice", prs=[pr]), commits_of("bob", prs=[pr])) == (1, 1)
    assert not any(days(main=[commit("x")]).values())  # on main with no linked login: nobody to credit


# --------------------------------------------------------------------------- the other counts


def test_pull_requests_reviews_and_items() -> None:
    pr = pull(1, merged_at="2026-12-11T04:00:00Z",
              reviews=[review("bob"), review("bob", state="COMMENTED"), review("bob", "2026-12-11T04:00:00Z"),
                       review("alice"), review("carol", state="PENDING")])
    d = days([pr], items=[{"owner": "carol", "closed_at": "2026-12-11T04:00:00Z"}, {"owner": "carol", "closed_at": None}])
    zero = dict.fromkeys(activity.COUNTS, 0)
    # A person's reviews of one pull request count once a day; own and pending reviews don't count.
    assert d["2026-12-10"] == {"alice": {**zero, "prs_opened": 1}, "bob": {**zero, "reviews": 1}}
    assert d["2026-12-11"] == {"alice": {**zero, "prs_merged": 1}, "bob": {**zero, "reviews": 1},
                               "carol": {**zero, "items_done": 1}}


def test_bots_are_left_out() -> None:
    pr = pull(1, "dependabot[bot]", (commit("a"), commit("b", login="github-actions[bot]")), merged_at=AS_OF,
              reviews=[review("github-advanced-security[bot]")])
    assert not any(days([pr], items=[{"owner": "dependabot[bot]", "closed_at": AS_OF}]).values())


# --------------------------------------------------------------------------- collecting


class FakeGitHub:
    """Two pages of pull requests, a second page of commits, and one page of main's history."""

    owner, name = "owner", "repo"

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def node(self, oid: str, login: str | None = "alice") -> dict:
        return {"oid": oid, "messageHeadline": oid, "authoredDate": "2026-12-10T12:00:00Z",
                "parents": {"totalCount": 1}, "author": {"user": login and {"login": login}}}

    def pr(self, number: int, updated: str, more: bool = False) -> dict:
        return {"number": number, "updatedAt": updated, "createdAt": updated, "mergedAt": None, "mergeCommit": None,
                "author": {"__typename": "User", "login": "alice"},
                "reviews": {"pageInfo": {"hasNextPage": False}, "nodes": [
                    {"author": {"__typename": "Bot", "login": "scanner"}, "submittedAt": updated, "state": "COMMENTED"}]},
                "commits": {"pageInfo": {"hasNextPage": more, "endCursor": "c1"},
                            "nodes": [{"commit": self.node(f"{number}a", None)}]}}

    def graphql(self, query: str, **v):
        self.calls.append(v)
        last = {"hasNextPage": False, "endCursor": None}
        if "history(" in query:
            return {"repository": {"defaultBranchRef": {"target": {"history": {
                "pageInfo": last, "nodes": [self.node("direct")]}}}}}
        if "pullRequest(" in query:
            assert (v["i"], v["after"]) == (3, "c1")
            return {"repository": {"pullRequest": {"commits": {"pageInfo": last, "nodes": [{"commit": self.node("3b")}]}}}}
        if v["after"] is None:
            page, nodes = {"hasNextPage": True, "endCursor": "p1"}, [self.pr(3, "2026-12-10T12:00:00Z", more=True)]
        else:  # the old pull request ends the listing, though GitHub has more pages
            page, nodes = {"hasNextPage": True, "endCursor": "p2"}, [self.pr(3, "2026-12-10T12:00:00Z"), self.pr(1, "2026-11-01T00:00:00Z")]
        return {"repository": {"pullRequests": {"pageInfo": page, "nodes": nodes}}}


def test_collect_reads_every_page_and_stops_at_the_window() -> None:
    gh = FakeGitHub()
    raw = activity.collect(gh, as_of=AS_OF)
    assert [p["number"] for p in raw["prs"]] == [3]
    assert [c["oid"] for c in raw["prs"][0]["commits"]] == ["3a", "3b"]
    assert [c["author"] for c in raw["prs"][0]["commits"]] == ["", "alice"]
    assert raw["prs"][0]["reviews"][0]["author"] == "scanner[bot]"  # GraphQL gives a bot's login without the suffix
    assert [c["oid"] for c in raw["main"]] == ["direct"]
    assert gh.calls[-1]["since"] == "2026-11-12T03:00:00Z"
    assert len(gh.calls) == 4


def test_queries_ask_for_no_list_inside_a_commit() -> None:
    # A list per commit costs about 50 points a page of the token's hourly limit instead of 1.
    fields = activity.COMMIT_FIELDS
    assert "first:" not in fields and "last:" not in fields
    assert "email" not in activity.PRS_QUERY + activity.COMMITS_QUERY + activity.MAIN_QUERY


def test_main_fills_the_calendar(tmp_path: Path) -> None:
    fixtures = Path(__file__).parent / "fixtures"
    given = json.loads((fixtures / "leaderboard" / "contributions.json").read_text(encoding="utf-8"))
    given["activity"] = {"prs": [pull(1, "alice", (commit("a"),))], "main": [commit("direct", login="bob")]}
    (tmp_path / "in.json").write_text(json.dumps(given), encoding="utf-8")
    (tmp_path / "index.html").write_text((STATUS_DIR / "index.html").read_text(encoding="utf-8"), encoding="utf-8")
    assert rp.main(["--roadmap", str(fixtures / "roadmap_progress"), "--out", str(tmp_path), "--as-of", AS_OF,
                    "--issues", str(fixtures / "leaderboard" / "issues.json"),
                    "--contributions", str(tmp_path / "in.json")]) == 0
    data = json.loads((tmp_path / "roadmap-progress.json").read_text(encoding="utf-8"))
    day = {d["date"]: d["people"] for d in data["activity"]["days"]}["2026-12-10"]
    assert (day["alice"]["commits"], day["alice"]["prs_opened"], day["bob"]["commits"]) == (1, 1, 1)
    done = sum(p["items_done"] for d in data["activity"]["days"] for p in d["people"].values())
    assert done == sum(r["items"] for r in data["contributors"]["last_30_days"]) > 0


# --------------------------------------------------------------------------- data file and page


def test_committed_data_holds_logins_and_counts_only() -> None:
    data = json.loads((STATUS_DIR / "roadmap-progress.json").read_text(encoding="utf-8"))["activity"]
    assert len(data["days"]) == data["window_days"] == activity.WINDOW_DAYS == 30
    for day in data["days"]:
        for login, counts in day["people"].items():
            assert re.fullmatch(r"[A-Za-z0-9-]+", login)
            assert tuple(counts) == activity.COUNTS and all(type(n) is int for n in counts.values())


def test_page_draws_the_calendar() -> None:
    page = (STATUS_DIR / "index.html").read_text(encoding="utf-8")
    assert 'id="activity"' in page and "data.activity" in page
    for level in range(1, 5):
        assert page.count(f"--l{level}:") == 2, level  # light and dark
    assert ".none {" in page and page.count('" none"') == 2  # an empty day is an outline, in the grid and the legend
    for count in activity.COUNTS:
        assert f'["{count}", ' in page, count  # a line of the tooltip
    for event, action in (("mouseenter", "open"), ("focus", "open"), ("click", "open"), ("mouseleave", "hide"), ("blur", "hide")):
        assert f'node.addEventListener("{event}", {action})' in page, event  # mouse, keyboard, touch
    assert 'if (e.key === "Escape") hide();' in page and "ArrowLeft: -1" in page
    assert '"aria-label": text' in page and "aria-pressed" in page
    for fact in ("Busiest day", "Busiest week", "Active days"):
        assert fact in page


def lightness(colour: str) -> float:
    """OKLab lightness of `#rrggbb`, 0 to 100: equal steps look equal."""
    r, g, b = (
        c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
        for c in (int(colour[i : i + 2], 16) / 255 for i in (1, 3, 5))
    )
    long = (0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b) ** (1 / 3)
    medium = (0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b) ** (1 / 3)
    short = (0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b) ** (1 / 3)
    return 100 * (0.2104542553 * long + 0.7936177850 * medium - 0.0040720468 * short)


def test_levels_are_easy_to_tell_apart() -> None:
    page = (STATUS_DIR / "index.html").read_text(encoding="utf-8")
    light, dark = zip(*(re.findall(rf"--l{level}: (#[0-9a-f]{{6}});", page) for level in range(1, 5)), strict=True)
    for colours, direction in ((light, -1), (dark, 1)):  # busier days are darker on light, lighter on dark
        steps = [direction * (lightness(b) - lightness(a)) for a, b in zip(colours, colours[1:], strict=False)]
        assert min(steps) >= 15, (colours, steps)


def test_page_keeps_its_colours_under_dark_reader() -> None:
    # The extension darkens light colours, so the busiest level came out darker than the one before it.
    assert '<meta name="darkreader-lock">' in (STATUS_DIR / "index.html").read_text(encoding="utf-8")


def test_page_names_no_contributor_itself() -> None:
    page = (STATUS_DIR / "index.html").read_text(encoding="utf-8")
    data = json.loads((STATUS_DIR / "roadmap-progress.json").read_text(encoding="utf-8"))["activity"]
    written = re.sub(r'(id="roadmap-data">).*?(</script>)', r"\1\2", page, flags=re.S)
    logins = {login for day in data["days"] for login in day["people"]}
    assert logins and not [login for login in logins if login in written]


def test_rules_are_documented() -> None:
    doc = (ROOT / "docs" / "03-engineering" / "work-management.md").read_text(encoding="utf-8")
    section = doc.split("### Contribution calendar", 1)[1].split("\n### ", 1)[0]
    for rule in ("Brasília", "squash", "Bots", "linked"):
        assert rule in section, rule
