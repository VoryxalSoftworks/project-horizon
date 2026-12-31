"""Tests for the workbot, against an in-memory fake of the GitHub API."""

from __future__ import annotations

import datetime as dt
import itertools
import re
import threading
import urllib.parse

import pytest

import workbot as wb

REPO = "acme/horizon"
T0 = dt.datetime(2027, 1, 4, 9, 0, tzinfo=dt.timezone.utc)


def body(prereqs: str = "_No response_", evidence: str = "merged-pr", details: str = "_No response_",
         roadmap: str | None = "p0-sample") -> str:
    return (
        "### Outcome\n\nSomething useful exists.\n\n"
        "### Acceptance criteria\n\n- [ ] it works\n\n"
        f"### Prerequisites\n\n{prereqs}\n\n"
        f"### Completion evidence\n\n{evidence}\n\n"
        f"### Evidence details\n\n{details}\n"
        + (f"\n### Area\n\nplatform\n\n<!-- roadmap:{roadmap} -->\n" if roadmap else "")
    )


class FakeGitHub(wb.GitHub):
    """Just enough of the REST API for the bot's logic."""

    def __init__(self) -> None:
        super().__init__("token", REPO)
        self.issues: dict[int, dict] = {}
        self.comments_: dict[int, list[dict]] = {}
        self.refs: dict[str, str] = {}
        self.commits: dict[str, dict] = {}
        self.statuses: list[dict] = []
        self.roles: dict[str, str] = {}
        self.pr_links: dict[int, list[int]] = {}  # pr -> issues it closes
        self.prs: dict[int, dict] = {}
        self.pr_files: dict[int, list[str]] = {}
        self.events: dict[int, list[dict]] = {}
        self.check_runs: dict[str, list[dict]] = {}  # commit sha -> check runs
        self.actions_runs: dict[int, dict] = {}
        self.closers: dict[int, list[dict | None]] = {}  # issue -> what closed it, oldest first
        self.main_runs: list[dict] = []  # runs of ci.yml, newest first
        self.contains: dict[str, set[str]] = {}  # commit sha -> the commits it contains
        self.requests: list[str] = []
        self.ids = itertools.count(1000)
        self.clock = T0
        self.lock = threading.Lock()

    # -- helpers for tests -------------------------------------------------
    def add_issue(self, number: int, text: str, labels=("kind:work",), state="open", reason=None,
                  milestone: str | None = "M0.1 Local foundation") -> dict:
        issue = {"number": number, "id": number * 10, "title": f"Issue {number}", "body": text, "state": state,
                 "state_reason": reason, "labels": [{"name": l} for l in labels], "assignees": [],
                 "milestone": {"number": 1, "title": milestone} if milestone else None,
                 "created_at": wb.iso(T0 - dt.timedelta(days=1)), "html_url": f"https://github.com/{REPO}/issues/{number}"}
        self.issues[number] = issue
        self.comments_[number] = []
        return issue

    def add_comment(self, number: int, login: str, text: str, at: dt.datetime) -> dict:
        c = {"id": next(self.ids), "user": {"login": login}, "body": text, "created_at": wb.iso(at),
             "html_url": f"https://github.com/{REPO}/issues/{number}#c"}
        self.comments_[number].append(c)
        return c

    def label_names(self, number: int) -> set[str]:
        return {l["name"] for l in self.issues[number]["labels"]}

    # -- API ------------------------------------------------------------------
    def role(self, login, agent_logins=()):
        if login in agent_logins:
            return "write"
        return self.roles.get(login, "none")

    def graphql(self, query, **v):
        n = v.get("i") or v.get("p")
        if "closedByPullRequestsReferences" in query:
            nodes = [{"number": p, "isDraft": self.prs[p].get("draft", False), "author": {"login": self.prs[p]["user"]["login"]},
                      "headRefOid": self.prs[p]["head"]["sha"], "url": "u", "merged": self.prs[p].get("merged", False),
                      "mergeCommit": {"oid": self.prs[p]["merge_commit_sha"]} if self.prs[p].get("merge_commit_sha") else None}
                     for p, issues in self.pr_links.items() if n in issues
                     and ("includeClosedPrs:true" in query or self.prs[p]["state"] == "open")]
            return {"repository": {"issue": {
                "closedByPullRequestsReferences": {"nodes": nodes},
                "timelineItems": {"nodes": [{"closer": c} for c in self.closers.get(n, [])]}}}}
        if "closingIssuesReferences" in query:
            return {"repository": {"pullRequest": {"closingIssuesReferences": {"nodes": [{"number": i} for i in self.pr_links.get(n, [])]}}}}
        raise AssertionError(query)

    def request(self, method, path, body=None):  # noqa: C901 - a routing table
        with self.lock:
            path = path.replace(f"/repos/{REPO}", "")
            self.requests.append(path)
            if path == "":
                return {"default_branch": "main"}
            path, _, qs = path.partition("?")
            q = urllib.parse.parse_qs(qs)
            if q.get("page", ["1"])[0] != "1":
                return []
            m = re.fullmatch(r"/issues/(\d+)", path)
            if m:
                issue = self.issues[int(m.group(1))]
                if method == "PATCH":
                    if "assignees" in body:
                        issue["assignees"] = [{"login": a} for a in body["assignees"]]
                    if "state" in body:
                        issue["state"] = body["state"]
                        issue["state_reason"] = body.get("state_reason") or ("reopened" if body["state"] == "open" else "completed")
                        event = "reopened" if body["state"] == "open" else "closed"
                        self.events.setdefault(issue["number"], []).append(
                            {"event": event, "actor": {"login": "github-actions[bot]"}})
                return issue
            m = re.fullmatch(r"/issues/(\d+)/comments", path)
            if m:
                n = int(m.group(1))
                if method == "POST":
                    return self.add_comment(n, "github-actions[bot]", body["body"], self.clock)
                return list(self.comments_[n])
            m = re.fullmatch(r"/issues/comments/(\d+)(/reactions)?", path)
            if m:
                if not m.group(2):
                    for cs in self.comments_.values():
                        for c in cs:
                            if c["id"] == int(m.group(1)):
                                c["body"] = body["body"]
                return {}
            m = re.fullmatch(r"/issues/(\d+)/labels(?:/(.+))?", path)
            if m:
                issue = self.issues[int(m.group(1))]
                if method == "POST":
                    for l in body["labels"]:
                        if l not in self.label_names(issue["number"]):
                            issue["labels"].append({"name": l})
                elif method == "DELETE":
                    name = urllib.parse.unquote(m.group(2))
                    issue["labels"] = [l for l in issue["labels"] if l["name"] != name]
                return {}
            m = re.fullmatch(r"/issues/(\d+)/assignees", path)
            if m:
                issue = self.issues[int(m.group(1))]
                if method == "DELETE":
                    issue["assignees"] = [a for a in issue["assignees"] if a["login"] not in body["assignees"]]
                else:
                    issue["assignees"] += [{"login": a} for a in body["assignees"]]
                return issue
            if re.fullmatch(r"/issues/\d+/dependencies/blocked_by", path):
                raise wb.GitHubError(404, "Not Found")
            if path == "/issues":
                label = q.get("labels", [""])[0]
                state = q.get("state", ["open"])[0]
                return [i for i in self.issues.values() if label in {l["name"] for l in i["labels"]}
                        and (state == "all" or i["state"] == state)]
            if path == "/git/trees":
                if not body["tree"]:  # like GitHub: "Invalid tree info"
                    raise wb.GitHubError(422, "Invalid tree info")
                return {"sha": f"t{next(self.ids)}"}
            if path == "/git/commits" and method == "POST":
                sha = f"c{next(self.ids)}"
                self.commits[sha] = {"sha": sha, "message": body["message"], "committer": {"date": wb.iso(self.clock)}}
                return self.commits[sha]
            m = re.fullmatch(r"/git/commits/(\w+)", path)
            if m:
                return self.commits[m.group(1)]
            m = re.fullmatch(r"/git/matching-refs/(.+)", path)
            if m:
                return [{"ref": ref} for ref in self.refs if ref.startswith("refs/" + m.group(1))]
            if path == "/git/refs" and method == "POST":
                if body["ref"] in self.refs:
                    raise wb.GitHubError(422, "Reference already exists")
                self.refs[body["ref"]] = body["sha"]
                return {"ref": body["ref"]}
            m = re.fullmatch(r"/git/refs?/(.+)", path)
            if m:
                ref = "refs/" + m.group(1)
                if ref not in self.refs:
                    raise wb.GitHubError(404, "Not Found")
                if method == "DELETE":
                    del self.refs[ref]
                    return None
                return {"object": {"sha": self.refs[ref]}}
            m = re.fullmatch(r"/pulls/(\d+)", path)
            if m:
                return self.prs[int(m.group(1))]
            m = re.fullmatch(r"/pulls/(\d+)/files", path)
            if m:
                return [{"filename": f} for f in self.pr_files.get(int(m.group(1)), [])]
            m = re.fullmatch(r"/statuses/(\w+)", path)
            if m:
                self.statuses.append({"sha": m.group(1), **body})
                return {}
            m = re.fullmatch(r"/commits/(\w+)/check-runs", path)
            if m:
                runs = self.check_runs.get(m.group(1), [])
                return {"total_count": len(runs), "check_runs": list(runs)}
            m = re.fullmatch(r"/commits/(\w+)/status", path)
            if m:
                latest = {s["context"]: s for s in self.statuses if s["sha"] == m.group(1)}
                return {"statuses": list(latest.values())}
            m = re.fullmatch(r"/actions/runs/(\d+)", path)
            if m:
                if int(m.group(1)) not in self.actions_runs:
                    raise wb.GitHubError(404, "Not Found")
                return self.actions_runs[int(m.group(1))]
            if path == "/actions/workflows/ci.yml/runs":  # unfiltered: the bot must not trust the query alone
                return {"total_count": len(self.main_runs), "workflow_runs": list(self.main_runs)}
            m = re.fullmatch(r"/compare/(\w+)\.\.\.(\w+)", path)
            if m:
                base, head = m.groups()
                if base not in self.contains.get(head, {base}):
                    return {"status": "diverged"}
                return {"status": "identical" if base == head else "ahead"}
            m = re.fullmatch(r"/commits/(\w+)/pulls", path)
            if m:
                return [pr for pr in self.prs.values() if m.group(1) in (pr.get("merge_commit_sha"), pr["head"]["sha"])]
            m = re.fullmatch(r"/issues/(\d+)/events", path)
            if m:
                return list(self.events.get(int(m.group(1)), []))
            raise AssertionError(f"unrouted {method} {path}")


@pytest.fixture
def gh() -> FakeGitHub:
    g = FakeGitHub()
    g.roles.update({"alice": "write", "bob": "write", "mia": "maintain", "rita": "read"})
    return g


def make_bot(gh: FakeGitHub, at: dt.datetime = T0) -> wb.Bot:
    gh.clock = at
    return wb.Bot(gh, wb.Config(), clock=at)


def claim(bot: wb.Bot, gh: FakeGitHub, n: int, who: str, at: dt.datetime, text: str = "/claim") -> None:
    gh.clock = at
    bot.clock = at
    c = gh.add_comment(n, who, text, at)
    bot.cmd_claim(gh.issues[n], who, wb.command_of(text)[1], c)


# --------------------------------------------------------------------------- parsing


def test_parse_sections_and_prerequisites():
    issue = {"number": 7, "body": body(prereqs=f"- #3\n- https://github.com/{REPO}/issues/5\n- #7 (self)")}
    assert wb.prerequisites_of(issue, REPO) == [3, 5]
    assert wb.prerequisites_of({"number": 1, "body": body()}, REPO) == []


def test_evidence_kind_defaults_to_merged_pr():
    assert wb.evidence_of({"body": body(evidence="workflow-run", details="workflow: infra-staging.yml")}) == (
        "workflow-run", "workflow: infra-staging.yml")
    assert wb.evidence_of({"body": "no sections"}) == ("merged-pr", "")


@pytest.mark.parametrize("text,ok", [
    ("/update\nChanged: wrote the ingestion contract and its tests\nNext: wire the gateway\nBlockers: None\nLinks: #42", True),
    ("/update\n**Changed:** added RLS policies to the catalog schema\n**Next:** roles\n**Blockers:** none\nhttps://github.com/x/y/pull/3", True),
    ("/update\n### Changed\nmigrated the forecast table to monthly partitions\n### Next\nretention job\n### Blockers\nNone\n#12", True),
    ("/update\nChanged: stuff\nNext: more\nBlockers: None\n#1", False),           # Changed too short
    ("/update\nChanged: wrote the ingestion contract and its tests\nBlockers: None\n#1", False),  # no Next
    ("/update\nChanged: wrote the ingestion contract and its tests\nNext: x\nBlockers: None", False),  # no link
])
def test_validate_update(text, ok):
    assert wb.validate_update(text).ok is ok


def test_next_inside_changed_is_not_a_field():
    check = wb.validate_update("/update\nChanged: refactored the loader so\nnext week we can batch\nNext: batch\nBlockers: None\n#3")
    assert check.ok and check.fields["next"] == "batch"


def test_command_parsing():
    assert wb.command_of("  /claim @bob") == ("claim", "@bob")
    assert wb.command_of("please /claim") is None


# --------------------------------------------------------------------------- claims


def test_claim_sets_owner_status_and_card(gh):
    gh.add_issue(1, body())
    bot = make_bot(gh)
    claim(bot, gh, 1, "alice", T0)
    assert gh.issues[1]["assignees"] == [{"login": "alice"}]
    assert "status:claimed" in gh.label_names(1)
    card = [c for c in gh.comments_[1] if c["body"].startswith(wb.CARD_MARK)]
    assert len(card) == 1 and '"owner": "alice"' in card[0]["body"]


def test_concurrent_claims_have_exactly_one_winner(gh):
    gh.add_issue(1, body())
    results = []

    def attempt(who):
        bot = make_bot(gh)
        won, current = bot.try_lock(1, who, who)
        results.append((who, won, current.owner))

    threads = [threading.Thread(target=attempt, args=(w,)) for w in ("alice", "bob", "alice", "bob")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    winners = [r for r in results if r[1]]
    assert len(winners) == 1
    assert all(r[2] == winners[0][0] for r in results)


def test_second_claim_is_refused(gh):
    gh.add_issue(1, body())
    bot = make_bot(gh)
    claim(bot, gh, 1, "alice", T0)
    claim(bot, gh, 1, "bob", T0 + dt.timedelta(minutes=1))
    assert gh.issues[1]["assignees"] == [{"login": "alice"}]
    assert "already claimed by @alice" in gh.comments_[1][-1]["body"]


def test_read_only_user_cannot_claim(gh):
    gh.add_issue(1, body())
    bot = make_bot(gh)
    claim(bot, gh, 1, "rita", T0)
    assert gh.issues[1]["assignees"] == []
    assert "refs/claims/issue-1" not in gh.refs


def test_maintainer_can_claim_for_someone(gh):
    gh.add_issue(1, body())
    bot = make_bot(gh)
    claim(bot, gh, 1, "mia", T0, "/claim @bob")
    assert gh.issues[1]["assignees"] == [{"login": "bob"}]


def test_agent_app_can_claim_when_configured(gh):
    gh.add_issue(1, body())
    bot = wb.Bot(gh, wb.Config(agent_logins=("horizon-agent[bot]",)), clock=T0)
    claim(bot, gh, 1, "horizon-agent[bot]", T0)
    assert gh.issues[1]["assignees"] == [{"login": "horizon-agent[bot]"}]


@pytest.mark.parametrize("roadmap,milestone,missing", [
    (None, "M0.1 Local foundation", "backlog entry"),
    ("p0-sample", None, "milestone"),
    (None, None, "backlog entry"),
])
def test_claim_refused_without_a_roadmap_marker_or_milestone(gh, roadmap, milestone, missing):
    gh.add_issue(1, body(roadmap=roadmap), milestone=milestone)
    bot = make_bot(gh)
    claim(bot, gh, 1, "alice", T0)
    assert gh.issues[1]["assignees"] == []
    assert "refs/claims/issue-1" not in gh.refs
    reply = gh.comments_[1][-1]["body"]
    assert "not on the roadmap" in reply and missing in reply and ".github/roadmap/backlog/" in reply
    assert "no a " not in reply


def test_claim_allowed_once_mapped(gh):
    gh.add_issue(1, body(roadmap=None), milestone=None)
    bot = make_bot(gh)
    claim(bot, gh, 1, "alice", T0)
    gh.issues[1]["body"] = body()
    gh.issues[1]["milestone"] = {"number": 1, "title": "M0.1 Local foundation"}
    claim(bot, gh, 1, "alice", T0 + dt.timedelta(minutes=1))
    assert gh.issues[1]["assignees"] == [{"login": "alice"}]


def test_roadmap_check_can_be_turned_off(gh):
    gh.add_issue(1, body(roadmap=None), milestone=None)
    bot = wb.Bot(gh, wb.Config(require_roadmap=False), clock=T0)
    claim(bot, gh, 1, "alice", T0)
    assert gh.issues[1]["assignees"] == [{"login": "alice"}]


# --------------------------------------------------------------------------- dependencies


def test_blocked_issue_cannot_be_claimed_then_becomes_eligible(gh):
    gh.add_issue(1, body())
    gh.add_issue(2, body(prereqs="- #1"))
    bot = make_bot(gh)
    assert bot.refresh(2) == "blocked"
    claim(bot, gh, 2, "alice", T0)
    assert gh.issues[2]["assignees"] == [] and "status:blocked" in gh.label_names(2)

    # Closed without verified evidence still blocks.
    gh.issues[1].update(state="closed", state_reason="completed")
    assert bot.refresh(2) == "blocked"
    # Verified evidence unblocks.
    gh.issues[1]["labels"].append({"name": wb.VERIFIED_LABEL})
    assert bot.refresh(2) == "ready"
    claim(bot, gh, 2, "alice", T0 + dt.timedelta(minutes=5))
    assert gh.issues[2]["assignees"] == [{"login": "alice"}]


def test_not_planned_prerequisite_keeps_dependent_blocked(gh):
    gh.add_issue(1, body(), state="closed", reason="not_planned", labels=("kind:work", wb.VERIFIED_LABEL))
    gh.add_issue(2, body(prereqs="#1"))
    assert make_bot(gh).refresh(2) == "blocked"


def test_moving_to_in_progress_is_reverted_when_blocked(gh):
    gh.add_issue(1, body())
    gh.add_issue(2, body(prereqs="#1"), labels=("kind:work", "status:in-progress"))
    bot = make_bot(gh)
    bot.on_status_label(gh.issues[2], "status:in-progress", "alice")
    assert gh.label_names(2) == {"kind:work", "status:blocked"}
    assert "reverted" in gh.comments_[2][-1]["body"]


def test_start_moves_claimed_issue_to_in_progress(gh):
    gh.add_issue(1, body())
    bot = make_bot(gh)
    claim(bot, gh, 1, "alice", T0)
    c = gh.add_comment(1, "alice", "/start", T0)
    bot.cmd_start(gh.issues[1], "alice", c)
    assert "status:in-progress" in gh.label_names(1)


def test_manual_assignment_without_claim_is_reverted(gh):
    gh.add_issue(1, body())
    gh.issues[1]["assignees"] = [{"login": "bob"}]
    make_bot(gh).on_assigned(gh.issues[1], "bob", "bob")
    assert gh.issues[1]["assignees"] == []


# --------------------------------------------------------------------------- 48-hour rule


def valid_update(gh, n, who, at):
    return gh.add_comment(n, who, "/update\nChanged: finished the loader and its tests\nNext: open the PR\nBlockers: None\nLinks: #9", at)


def test_reminder_then_expiry_returns_issue_to_ready(gh):
    gh.add_issue(1, body())
    bot = make_bot(gh)
    claim(bot, gh, 1, "alice", T0)

    make_bot(gh, T0 + dt.timedelta(hours=30)).sweep()
    assert not any(wb.REMINDER_MARK in c["body"] for c in gh.comments_[1])

    make_bot(gh, T0 + dt.timedelta(hours=37)).sweep()
    make_bot(gh, T0 + dt.timedelta(hours=38)).sweep()  # no duplicate reminder
    assert sum(wb.REMINDER_MARK in c["body"] for c in gh.comments_[1]) == 1

    make_bot(gh, T0 + dt.timedelta(hours=48, minutes=1)).sweep()
    assert gh.issues[1]["assignees"] == []
    assert "refs/claims/issue-1" not in gh.refs
    assert "status:ready" in gh.label_names(1)
    assert "expired" in gh.comments_[1][-1]["body"] and "Ready" in gh.comments_[1][-1]["body"]


def test_an_expired_claim_names_the_work_so_far_and_only_that_issues(gh):
    gh.add_issue(1, body())
    gh.refs |= {"refs/heads/wip/1-grid": "a", "refs/heads/wip/12-other": "b"}
    claim(make_bot(gh), gh, 1, "alice", T0)
    make_bot(gh, T0 + dt.timedelta(hours=48, minutes=1)).sweep()
    said = gh.comments_[1][-1]["body"]
    assert "wip/1-grid" in said and "goes on from there" in said and "wip/12" not in said


def test_the_saved_work_goes_with_the_issue(gh):
    gh.add_issue(1, body())
    gh.refs |= {"refs/heads/wip/1-grid": "a", "refs/heads/wip/12-other": "b", "refs/heads/feat/1-grid": "c"}
    bot = make_bot(gh)
    bot.mark_done(gh.issues[1], None, "merged")
    assert [ref for ref in gh.refs if ref.startswith("refs/heads/")] == ["refs/heads/wip/12-other", "refs/heads/feat/1-grid"]


def test_valid_update_resets_deadline_invalid_does_not(gh):
    gh.add_issue(1, body())
    bot = make_bot(gh)
    claim(bot, gh, 1, "alice", T0)
    gh.add_comment(1, "alice", "/update\nChanged: busy\nNext: x\nBlockers: none", T0 + dt.timedelta(hours=40))
    gh.add_comment(1, "bob", "/update\nChanged: not the owner so this must not count\nNext: x\nBlockers: none\n#3",
                   T0 + dt.timedelta(hours=41))
    make_bot(gh, T0 + dt.timedelta(hours=49)).sweep()
    assert gh.issues[1]["assignees"] == []  # neither update counted

    claim(bot, gh, 1, "alice", T0 + dt.timedelta(hours=50))
    valid_update(gh, 1, "alice", T0 + dt.timedelta(hours=90))
    make_bot(gh, T0 + dt.timedelta(hours=100)).sweep()
    assert gh.issues[1]["assignees"] == [{"login": "alice"}]  # 90 + 48 > 100


def test_expired_claim_with_open_prerequisite_returns_to_blocked(gh):
    gh.add_issue(1, body(), state="closed", reason="completed", labels=("kind:work", wb.VERIFIED_LABEL))
    gh.add_issue(2, body(prereqs="#1"))
    bot = make_bot(gh)
    claim(bot, gh, 2, "alice", T0)
    gh.issues[1].update(state="open")  # prerequisite reopened during the claim
    make_bot(gh, T0 + dt.timedelta(hours=49)).sweep()
    assert "status:blocked" in gh.label_names(2)


# --------------------------------------------------------------------------- pull requests


def status(gh, context):
    return next(s["state"] for s in reversed(gh.statuses) if s["context"] == context)


def add_pr(gh, number, author, closes):
    gh.prs[number] = {"number": number, "state": "open", "user": {"login": author, "type": "User"},
                      "head": {"sha": f"sha{number}"}, "html_url": "u", "labels": []}
    gh.pr_links[number] = closes


def test_pr_gate(gh):
    gh.add_issue(1, body())
    gh.add_issue(2, body(prereqs="#1"))
    bot = make_bot(gh)
    add_pr(gh, 10, "alice", [1])
    assert bot.gate_pr(10) is False  # not claimed
    claim(bot, gh, 1, "bob", T0)
    assert bot.gate_pr(10) is False  # claimed by someone else
    add_pr(gh, 11, "bob", [1])
    assert bot.gate_pr(11) is True
    assert status(gh, "horizon/dependencies") == "success"
    assert "status:in-review" in gh.label_names(1)

    add_pr(gh, 12, "alice", [])
    assert bot.gate_pr(12) is False  # no linked issue


def test_pr_gate_fails_on_unmet_prerequisite_and_recovers(gh):
    gh.add_issue(1, body())
    gh.add_issue(2, body(prereqs="#1"))
    bot = make_bot(gh)
    gh.refs["refs/claims/issue-2"] = "c1"  # claimed earlier, before #1 was reopened
    gh.commits["c1"] = {"message": '{"owner": "alice", "claimed_at": "2027-01-04T09:00:00Z"}'}
    add_pr(gh, 20, "alice", [2])
    assert bot.gate_pr(20) is False
    gh.issues[1].update(state="closed", state_reason="completed")
    gh.issues[1]["labels"].append({"name": wb.VERIFIED_LABEL})
    bot.refresh_dependents(1)
    assert status(gh, "horizon/dependencies") == "success"


def test_acceptance_evidence(gh):
    gh.add_issue(1, body(evidence="acceptance"), state="closed", reason="completed")
    bot = make_bot(gh)
    bot.on_closed(gh.issues[1])
    assert gh.issues[1]["state"] == "open"  # reopened: no acceptance yet
    gh.add_comment(1, "alice", "/accept", T0)  # not a maintainer
    gh.issues[1]["state"] = "closed"
    bot.on_closed(gh.issues[1])
    assert gh.issues[1]["state"] == "open"
    gh.add_comment(1, "mia", "/accept", T0)
    gh.issues[1]["state"] = "closed"
    bot.on_closed(gh.issues[1])
    assert gh.issues[1]["state"] == "closed" and wb.VERIFIED_LABEL in gh.label_names(1)


def test_deploy_gate(gh):
    gh.add_issue(5, body(), labels=("kind:work", "gate:deploy-staging"))
    bot = make_bot(gh)
    assert bot.deploy_gate("staging", None, None, None) is False
    gh.issues[5].update(state="closed", state_reason="completed")
    gh.issues[5]["labels"].append({"name": wb.VERIFIED_LABEL})
    assert bot.deploy_gate("staging", None, None, None) is True
    assert bot.deploy_gate("production", "alice", "refs/tags/v1.0.0", "maintain") is False  # role
    assert bot.deploy_gate("production", "mia", "refs/heads/main", "maintain") is False  # not a tag
    assert bot.deploy_gate("production", "mia", "refs/tags/v1.0.0", "maintain") is True


# --------------------------------------------------------------------------- event dispatch


def comment_event(gh, n, who, text):
    c = gh.add_comment(n, who, text, gh.clock)
    return {"action": "created", "sender": {"login": who}, "issue": gh.issues[n], "comment": c}


def test_claim_through_event_dispatch(gh):
    gh.add_issue(1, body())
    wb.handle_event(make_bot(gh), "issue_comment", comment_event(gh, 1, "alice", "/claim"))
    assert gh.issues[1]["assignees"] == [{"login": "alice"}]


def test_failed_command_is_reported_on_the_issue(gh, monkeypatch):
    gh.add_issue(1, body())
    bot = make_bot(gh)
    monkeypatch.setattr(bot, "cmd_claim", lambda *a: (_ for _ in ()).throw(wb.GitHubError(500, "boom")))
    with pytest.raises(wb.GitHubError):
        wb.handle_event(bot, "issue_comment", comment_event(gh, 1, "alice", "/claim"))
    assert "failed inside workbot" in gh.comments_[1][-1]["body"]


def test_start_keeps_in_review_when_a_pr_is_open(gh):
    gh.add_issue(1, body())
    bot = make_bot(gh)
    claim(bot, gh, 1, "alice", T0)
    add_pr(gh, 10, "alice", [1])
    bot.gate_pr(10)
    bot.cmd_start(gh.issues[1], "alice", gh.add_comment(1, "alice", "/start", T0))
    assert "status:in-review" in gh.label_names(1) and "status:in-progress" not in gh.label_names(1)


# --------------------------------------------------------------------------- risk tiers


@pytest.mark.parametrize("paths, tier", [
    ([], 1),
    (["docs/03-engineering/testing-strategy.md", "backend/tests/test_api.py"], 1),
    (["backend/src/horizon/modules/planning/domain/cell.py", "backend/src/horizon/modules/planning/tests/t.py"], 1),
    (["backend/src/horizon/modules/planning/domain/a.py", "backend/src/horizon/modules/data/domain/b.py"], 2),
    (["backend/src/horizon/modules/planning/api.py"], 2),
    (["backend/pyproject.toml"], 2),
    (["Makefile"], 2),
    (["docs/03-engineering/x.md", "infra/helm/horizon-api/values.yaml"], 3),
    (["backend/src/horizon/core/tenancy.py"], 3),
    (["tools/CLAUDE.md"], 3),
    ([".github/workflows/ci.yml"], 3),
])
def test_change_tier(paths, tier):
    assert wb.change_tier(paths, wb.Config())[0] == tier


def label_event(gh, n, who, label="plan:approved"):
    gh.events.setdefault(n, []).append({"event": "labeled", "label": {"name": label}, "actor": {"login": who}})
    gh.issues[n]["labels"].append({"name": label})


def test_tier1_change_needs_no_approval(gh):
    gh.add_issue(1, body(), labels=("kind:work", "area:platform"))
    bot = make_bot(gh)
    claim(bot, gh, 1, "alice", T0)
    add_pr(gh, 30, "alice", [1])
    gh.pr_files[30] = ["docs/03-engineering/testing-strategy.md"]
    bot.gate_pr(30)
    assert status(gh, "horizon/approval") == "success"


def test_tier2_change_needs_maintainer_plan_approval(gh):
    gh.add_issue(1, body(), labels=("kind:work", "area:platform"))
    bot = make_bot(gh)
    claim(bot, gh, 1, "alice", T0)
    add_pr(gh, 31, "alice", [1])
    gh.pr_files[31] = ["backend/pyproject.toml"]
    bot.gate_pr(31)
    assert status(gh, "horizon/approval") == "failure"
    label_event(gh, 1, "bob")  # write role: not enough
    bot.gate_pr(31)
    assert status(gh, "horizon/approval") == "failure"
    label_event(gh, 1, "mia")  # maintainer
    bot.gate_pr(31)
    assert status(gh, "horizon/approval") == "success"
    assert status(gh, "horizon/dependencies") == "success"


def test_tier3_area_needs_approval_even_for_docs(gh):
    gh.add_issue(1, body(), labels=("kind:work", "area:security"))
    bot = make_bot(gh)
    claim(bot, gh, 1, "alice", T0)
    add_pr(gh, 32, "alice", [1])
    gh.pr_files[32] = ["docs/03-engineering/testing-strategy.md"]
    bot.gate_pr(32)
    assert status(gh, "horizon/approval") == "failure"


def test_plan_label_event_rechecks_open_prs(gh):
    gh.add_issue(1, body(), labels=("kind:work", "area:infra"))
    bot = make_bot(gh)
    claim(bot, gh, 1, "alice", T0)
    add_pr(gh, 33, "alice", [1])
    gh.pr_files[33] = ["infra/terraform/README.md"]
    bot.gate_pr(33)
    assert status(gh, "horizon/approval") == "failure"
    label_event(gh, 1, "mia")
    wb.handle_event(bot, "issues", {"action": "labeled", "label": {"name": "plan:approved"},
                                    "issue": gh.issues[1], "sender": {"login": "mia"}})
    assert status(gh, "horizon/approval") == "success"


# --------------------------------------------------------------------------- merged-pr evidence


def add_check(gh, sha, name, workflow="ci.yml", status="completed", conclusion="success"):
    """A GitHub Actions check run on ``sha``, from a job of ``.github/workflows/<workflow>``."""
    run_id = next(gh.ids)
    gh.actions_runs[run_id] = {"id": run_id, "path": f".github/workflows/{workflow}"}
    gh.check_runs.setdefault(sha, []).append({
        "id": next(gh.ids), "name": name, "status": status, "conclusion": conclusion,
        "app": {"slug": "github-actions"},
        "details_url": f"https://github.com/{REPO}/actions/runs/{run_id}/job/{next(gh.ids)}",
    })


def merged_pr(gh, number, closes):
    add_pr(gh, number, "alice", closes)
    gh.prs[number].update(state="closed", merged=True, merged_at=wb.iso(T0))


def green_main(gh, *contained, **change):
    """The newest `ci` run on main succeeded, on a commit that contains ``contained``."""
    run = {"path": ".github/workflows/ci.yml", "event": "push", "head_branch": "main", "status": "completed",
           "conclusion": "success", "head_sha": "main99", "html_url": "https://github.com/acme/horizon/actions/runs/99"}
    gh.main_runs.insert(0, run | change)
    gh.contains["main99"] = {"main99", *contained}


def merged_by_hand(gh, prereqs="_No response_", files=("docs/glossary.md",)):
    """Issue 1, closed by PR 50, which was merged as ``merge50`` while its `backend` check was red."""
    gh.add_issue(1, body(prereqs), state="closed", reason="completed")
    merged_pr(gh, 50, [1])
    gh.prs[50]["merge_commit_sha"] = "merge50"
    gh.pr_files[50] = list(files)
    add_check(gh, "sha50", "backend", conclusion="cancelled")


def test_merged_pr_accepts_green_main(gh):
    merged_by_hand(gh)
    green_main(gh, "merge50")
    make_bot(gh).on_closed(gh.issues[1])
    assert gh.issues[1]["state"] == "closed" and wb.VERIFIED_LABEL in gh.label_names(1)
    said = gh.comments_[1][-1]["body"]
    assert "#50" in said and "`merge50`" in said and "https://github.com/acme/horizon/actions/runs/99" in said


def test_commit_closed_issue_accepts_green_main(gh):
    # #189: its code was squashed in through another issue's PR, whose commit message says `Closes #1`.
    gh.add_issue(1, body(), state="closed", reason="completed")
    merged_pr(gh, 51, [2])
    gh.prs[51]["merge_commit_sha"] = "merge51"
    gh.closers[1] = [{"__typename": "Commit", "oid": "merge51"}, None]  # closed again by hand since
    green_main(gh, "merge51")
    ok, why = make_bot(gh).verify_evidence(gh.issues[1])
    assert ok and "#51" in why


def test_commit_without_a_merged_pr_is_refused(gh):
    # Pushed straight to main, or only the head of an open PR: nothing carried it through the merge gates.
    gh.add_issue(1, body(), state="closed", reason="completed")
    add_pr(gh, 52, "alice", [2])
    gh.closers[1] = [{"__typename": "Commit", "oid": "sha52"}]
    green_main(gh, "sha52")
    ok, why = make_bot(gh).verify_evidence(gh.issues[1])
    assert not ok and "no merged pull request" in why


def test_commit_of_a_merged_pr_that_is_not_its_merge_commit_is_refused(gh):
    gh.add_issue(1, body(), state="closed", reason="completed")
    merged_pr(gh, 54, [2])
    gh.prs[54]["merge_commit_sha"] = "merge54"
    gh.closers[1] = [{"__typename": "Commit", "oid": "sha54"}]
    green_main(gh, "sha54", "merge54")
    ok, why = make_bot(gh).verify_evidence(gh.issues[1])
    assert not ok and "no merged pull request" in why


def test_unknown_merge_commit_is_refused_with_a_reason(gh):
    merged_by_hand(gh)
    del gh.prs[50]["merge_commit_sha"]
    green_main(gh)
    ok, why = make_bot(gh).verify_evidence(gh.issues[1])
    assert not ok and "which commit" in why


def second_part(gh, files=("docs/glossary.md",)):
    """PR 55 also closes issue 1, merged by hand after PR 50 as ``merge55``."""
    merged_pr(gh, 55, [1])
    gh.prs[55]["merge_commit_sha"] = "merge55"
    gh.pr_files[55] = list(files)
    add_check(gh, "sha55", "backend", conclusion="failure")


def test_green_main_must_contain_every_part(gh):
    # The later part may be what broke main since.
    merged_by_hand(gh)
    second_part(gh)
    green_main(gh, "merge50")
    ok, why = make_bot(gh).verify_evidence(gh.issues[1])
    assert not ok and "`merge55`" in why
    green_main(gh, "merge50", "merge55")
    ok, why = make_bot(gh).verify_evidence(gh.issues[1])
    assert ok and "`merge50` (#50)" in why and "`merge55` (#55)" in why


def test_green_main_needs_plan_approval_for_every_part(gh):
    merged_by_hand(gh)  # Tier 1
    second_part(gh, files=["infra/terraform/main.tf"])  # Tier 3
    green_main(gh, "merge50", "merge55")
    ok, why = make_bot(gh).verify_evidence(gh.issues[1])
    assert not ok and "plan:approved" in why and "#55" in why


def test_green_head_never_asks_for_main(gh):
    gh.add_issue(1, body(), state="closed", reason="completed")
    merged_pr(gh, 53, [1])
    add_check(gh, "sha53", "backend")
    ok, why = make_bot(gh).verify_evidence(gh.issues[1])
    assert ok and "all checks green" in why
    assert not [r for r in gh.requests if "/actions/workflows/" in r]


def test_green_main_needs_prerequisites(gh):
    merged_by_hand(gh, prereqs="- #2")
    gh.add_issue(2, body())
    green_main(gh, "merge50")
    make_bot(gh).on_closed(gh.issues[1])
    assert gh.issues[1]["state"] == "open" and wb.VERIFIED_LABEL not in gh.label_names(1)
    assert "#2" in gh.comments_[1][-1]["body"]


def test_green_main_needs_plan_approval(gh):
    merged_by_hand(gh, files=["infra/terraform/main.tf"])
    green_main(gh, "merge50")
    ok, why = make_bot(gh).verify_evidence(gh.issues[1])
    assert not ok and "plan:approved" in why
    gh.issues[1]["labels"].append({"name": "plan:approved"})
    gh.events[1] = [{"event": "labeled", "label": {"name": "plan:approved"}, "actor": {"login": "mia"}}]
    ok, why = make_bot(gh).verify_evidence(gh.issues[1])
    assert ok, why


@pytest.mark.parametrize("change", [
    {"status": "queued", "conclusion": None},
    {"conclusion": "failure"},
    {"conclusion": "cancelled"},
    {"path": ".github/workflows/deploy.yml"},
    {"event": "pull_request"},
    {"head_branch": "feat/1"},
])
def test_green_main_refuses_any_other_run(gh, change):
    merged_by_hand(gh)
    green_main(gh, "merge50", **change)
    ok, why = make_bot(gh).verify_evidence(gh.issues[1])
    assert not ok and "failing or pending: backend" in why and "no successful `ci` run" in why


def test_green_main_must_contain_the_commit(gh):
    merged_by_hand(gh)
    green_main(gh)  # green, but older than the merge
    ok, why = make_bot(gh).verify_evidence(gh.issues[1])
    assert not ok and "failing or pending: backend" in why and "`merge50`" in why and "`main99`" in why


def test_merged_pr_ignores_own_pending_handle_run(gh):
    # The race on #1 / PR #154: merging fires workbot's pull_request_target `closed` run, whose `handle`
    # check sits on the PR head, while workbot's `issues: closed` run is already evaluating the evidence.
    gh.add_issue(1, body(), state="closed", reason="completed")
    merged_pr(gh, 40, [1])
    for job in ("backend", "docs", "workbot"):
        add_check(gh, "sha40", job)
    add_check(gh, "sha40", "handle", workflow="workbot.yml")  # an earlier event, done
    add_check(gh, "sha40", "handle", workflow="workbot.yml", status="in_progress", conclusion=None)  # the merge
    gh.statuses.append({"sha": "sha40", "context": "horizon/approval", "state": "success"})
    bot = make_bot(gh)
    ok, why = bot.verify_evidence(gh.issues[1])
    assert ok, why
    bot.on_closed(gh.issues[1])
    assert gh.issues[1]["state"] == "closed" and wb.VERIFIED_LABEL in gh.label_names(1)


@pytest.mark.parametrize("name", ["workbot", "handle"])
def test_merged_pr_still_fails_on_other_pending_check(gh, name):
    # CI's `workbot` job tests workbot, and a `handle` job in another workflow is not workbot's.
    gh.add_issue(1, body(), state="closed", reason="completed")
    merged_pr(gh, 41, [1])
    add_check(gh, "sha41", "backend")
    add_check(gh, "sha41", name, workflow="ci.yml", status="in_progress", conclusion=None)
    ok, why = make_bot(gh).verify_evidence(gh.issues[1])
    assert not ok and f"failing or pending: {name}" in why


def test_merged_pr_accepts_skipped_jobs(gh):
    # #338: `ci` skips the jobs a pull request's changes can't affect.
    gh.add_issue(1, body(), state="closed", reason="completed")
    merged_pr(gh, 44, [1])
    add_check(gh, "sha44", "docs")
    add_check(gh, "sha44", "backend", conclusion="skipped")
    ok, why = make_bot(gh).verify_evidence(gh.issues[1])
    assert ok, why


def test_merged_pr_still_fails_on_red_status(gh):
    gh.add_issue(1, body(), state="closed", reason="completed")
    merged_pr(gh, 42, [1])
    add_check(gh, "sha42", "backend")
    gh.statuses.append({"sha": "sha42", "context": "horizon/approval", "state": "failure"})
    ok, why = make_bot(gh).verify_evidence(gh.issues[1])
    assert not ok and "horizon/approval" in why


def test_merged_pr_only_own_checks_is_no_checks(gh):
    gh.add_issue(1, body(), state="closed", reason="completed")
    merged_pr(gh, 43, [1])
    add_check(gh, "sha43", "handle", workflow="workbot.yml", status="queued", conclusion=None)
    ok, why = make_bot(gh).verify_evidence(gh.issues[1])
    assert not ok and "no checks ran" in why


@pytest.mark.parametrize("change", [
    {"app": {"slug": "some-other-app"}},
    {"details_url": "https://ci.example.com/job/1"},
    {"details_url": f"https://github.com/{REPO}/actions/runs/999999/job/1"},  # run lookup fails
])
def test_merged_pr_counts_handle_check_it_cannot_prove_is_own(gh, change):
    gh.add_issue(1, body(), state="closed", reason="completed")
    merged_pr(gh, 44, [1])
    add_check(gh, "sha44", "backend")
    add_check(gh, "sha44", "handle", workflow="workbot.yml", status="in_progress", conclusion=None)
    gh.check_runs["sha44"][-1].update(change)
    ok, why = make_bot(gh).verify_evidence(gh.issues[1])
    assert not ok and "failing or pending: handle" in why


@pytest.mark.parametrize("conclusion", [None, "failure"])
def test_merged_pr_ignores_the_merge_robots_own_run(gh, conclusion):
    # #435 / PR #440: merge-when-ready still ran on the PR head when the evidence was read, 10 s after the merge.
    gh.add_issue(1, body(), state="closed", reason="completed")
    merged_pr(gh, 45, [1])
    add_check(gh, "sha45", "backend")
    add_check(gh, "sha45", "merge", workflow="merge-when-ready.yml", status="completed" if conclusion else "in_progress",
              conclusion=conclusion)
    ok, why = make_bot(gh).verify_evidence(gh.issues[1])
    assert ok, why


@pytest.mark.parametrize(("name", "workflow"), [("merge", "ci.yml"), ("merge", "workbot.yml"), ("handle", "merge-when-ready.yml")])
def test_merged_pr_counts_another_job_named_merge(gh, name, workflow):
    gh.add_issue(1, body(), state="closed", reason="completed")
    merged_pr(gh, 46, [1])
    add_check(gh, "sha46", "backend")
    add_check(gh, "sha46", name, workflow=workflow, status="in_progress", conclusion=None)
    ok, why = make_bot(gh).verify_evidence(gh.issues[1])
    assert not ok and f"failing or pending: {name}" in why


# ------------------------------------------------------------------- evidence that comes later


def said(gh, number, text):
    return sum(text in c["body"] for c in gh.comments_[number])


def test_sweep_closes_a_reopened_item_once_proven(gh):
    merged_by_hand(gh)
    gh.add_issue(2, body("- #1"))
    make_bot(gh).on_closed(gh.issues[1])
    assert gh.issues[1]["state"] == "open"
    make_bot(gh).sweep()
    assert gh.issues[1]["state"] == "open" and "status:blocked" in gh.label_names(2)
    green_main(gh, "merge50")
    make_bot(gh).sweep()
    assert gh.issues[1]["state"] == "closed" and gh.issues[1]["state_reason"] == "completed"
    assert wb.VERIFIED_LABEL in gh.label_names(1) and "status:in-review" not in gh.label_names(1)
    assert "status:ready" in gh.label_names(2)
    make_bot(gh).sweep()
    assert said(gh, 1, "Completion evidence verified") == 1


def test_sweep_says_nothing_while_evidence_is_missing(gh):
    merged_by_hand(gh)
    make_bot(gh).on_closed(gh.issues[1])
    before = len(gh.comments_[1])
    for _ in range(3):
        make_bot(gh).sweep()
    assert gh.issues[1]["state"] == "open" and len(gh.comments_[1]) == before


def test_sweep_leaves_what_a_person_reopened(gh):
    merged_by_hand(gh)
    make_bot(gh).on_closed(gh.issues[1])
    green_main(gh, "merge50")
    gh.events[1] += [{"event": "closed", "actor": {"login": "mia"}}, {"event": "reopened", "actor": {"login": "mia"}}]
    make_bot(gh).sweep()
    assert gh.issues[1]["state"] == "open" and "status:ready" in gh.label_names(1)


def test_sweep_leaves_an_item_that_was_never_closed(gh):
    gh.add_issue(1, body())
    merged_pr(gh, 47, [1])
    add_check(gh, "sha47", "backend")
    make_bot(gh).sweep()
    assert gh.issues[1]["state"] == "open" and "status:ready" in gh.label_names(1)


def test_sweep_reads_an_item_closed_without_a_run(gh):
    gh.add_issue(1, body(), state="closed", reason="completed", labels=("kind:work", "status:ready"))
    merged_pr(gh, 48, [1])
    add_check(gh, "sha48", "backend")
    gh.add_issue(2, body(), state="closed", reason="completed")  # nothing merged closes it
    gh.add_issue(3, body(), state="closed", reason="not_planned")
    make_bot(gh).sweep()
    assert gh.label_names(1) == {"kind:work", wb.VERIFIED_LABEL} and gh.issues[1]["state"] == "closed"
    assert gh.issues[2]["state"] == "open" and said(gh, 2, "Reopened: completion evidence is missing") == 1
    assert gh.issues[3]["state"] == "closed" and gh.comments_[3] == []


def test_sweep_leaves_a_closing_to_its_own_run(gh):
    gh.add_issue(1, body(), state="closed", reason="completed")["closed_at"] = wb.iso(T0 - dt.timedelta(minutes=5))
    make_bot(gh).sweep()
    assert gh.issues[1]["state"] == "closed" and gh.comments_[1] == []
    make_bot(gh, T0 + dt.timedelta(hours=1)).sweep()
    assert gh.issues[1]["state"] == "open"


def test_sweep_verifies_a_prerequisite_and_then_its_dependent(gh):
    # #280 waits for #270, whose number may be the higher one too.
    merged_by_hand(gh, prereqs="- #2")
    gh.add_issue(2, body(), state="closed", reason="completed")
    merged_pr(gh, 49, [2])
    add_check(gh, "sha49", "backend")
    green_main(gh, "merge50")
    make_bot(gh).sweep()
    for number in (1, 2):
        assert gh.issues[number]["state"] == "closed" and wb.VERIFIED_LABEL in gh.label_names(number)
        assert said(gh, number, "Reopened") == 0


def test_an_item_that_cannot_be_read_does_not_stop_the_sweep(gh, monkeypatch):
    for number in (1, 2):
        gh.add_issue(number, body(), state="closed", reason="completed")
        merged_pr(gh, 60 + number, [number])
        add_check(gh, f"sha{60 + number}", "backend")
    bot = make_bot(gh)
    read = bot.verify_evidence

    def fails_for_one(issue):
        if issue["number"] == 1:
            raise wb.GitHubError(502, "")
        return read(issue)

    monkeypatch.setattr(bot, "verify_evidence", fails_for_one)
    bot.sweep()
    assert gh.issues[1]["state"] == "closed" and wb.VERIFIED_LABEL not in gh.label_names(1)
    assert wb.VERIFIED_LABEL in gh.label_names(2)


def test_a_merged_item_waiting_for_acceptance_is_in_review(gh):
    gh.add_issue(1, body(evidence="acceptance"))
    bot = make_bot(gh)
    claim(bot, gh, 1, "alice", T0)
    merged_pr(gh, 56, [1])
    gh.issues[1].update(state="closed", state_reason="completed")
    bot.on_closed(gh.issues[1])
    make_bot(gh, T0 + dt.timedelta(hours=49)).sweep()  # the claim ends
    assert "status:in-review" in gh.label_names(1) and "In review" in gh.comments_[1][-1]["body"]
    gh.add_comment(1, "mia", "/accept", T0)
    make_bot(gh, T0 + dt.timedelta(hours=55)).sweep()
    assert gh.issues[1]["state"] == "closed" and wb.VERIFIED_LABEL in gh.label_names(1)


def test_a_reopened_item_with_nothing_merged_is_ready(gh):
    gh.add_issue(1, body(), state="closed", reason="completed")
    make_bot(gh).on_closed(gh.issues[1])
    assert gh.issues[1]["state"] == "open" and "status:ready" in gh.label_names(1)


# ------------------------------------------------------------------- the client


class FailingGitHub(wb.GitHub):
    def __init__(self, *answers) -> None:
        super().__init__("token", "o/r")
        self.answers = list(answers)

    def request(self, method, path, body=None):
        answer = self.answers.pop(0)
        if isinstance(answer, int):
            raise wb.GitHubError(answer, "")
        return answer


def test_a_read_is_tried_again_when_github_fails(monkeypatch):
    waits = []
    monkeypatch.setattr(wb.time, "sleep", waits.append)
    assert FailingGitHub(503, 500, {"ok": 1}).get("/x") == {"ok": 1}
    assert waits == [1, 3]
    gh = FailingGitHub(503, 503, 503, 503, {"never": 1})
    with pytest.raises(wb.GitHubError, match="503"):
        gh.get("/x")


def test_a_refusal_and_a_write_are_not_tried_again(monkeypatch):
    monkeypatch.setattr(wb.time, "sleep", lambda _: pytest.fail("waited"))
    with pytest.raises(wb.GitHubError, match="404"):
        FailingGitHub(404, {"ok": 1}).get("/x")
    with pytest.raises(wb.GitHubError, match="503"):
        FailingGitHub(503, {"ok": 1}).post("/x", {})
