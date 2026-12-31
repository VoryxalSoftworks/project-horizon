#!/usr/bin/env python3
"""Horizon workbot: claims, progress updates, dependencies and completion evidence.

The bot keeps GitHub issues honest about who owns what, what is blocked and
what evidence closes a piece of work. It runs from GitHub Actions on issue,
comment, pull-request and schedule events, and locally for maintenance.

Design notes (see docs/03-engineering/work-management.md):

* One accountable owner per issue. A claim is an atomic Git ref
  ``refs/claims/issue-<n>``: GitHub refuses to create a ref that already exists,
  so two simultaneous claims cannot both succeed. The ref points at a commit
  whose message is the claim record (owner, time), so the lock carries its own
  metadata.
* The 48-hour deadline is derived, not stored: ``max(claimed_at, last valid
  /update by the owner) + TTL``. Nothing can race on a stored deadline.
* Prerequisites are declared in the issue body (``### Prerequisites``) and are
  satisfied only when the prerequisite is closed as completed *and* carries the
  ``evidence:verified`` label, which only this bot adds after checking the
  evidence.
* Pull requests get two commit statuses, computed from default-branch code
  (``pull_request_target``), never from PR code: ``horizon/dependencies``
  (linked, claimed work item with its prerequisites done) and
  ``horizon/approval`` (the risk tier of the paths the PR changes, and the
  maintainer's ``plan:approved`` when that tier needs it).

Only the Python standard library is used, so the bot runs on any runner.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

CONFIG_PATH = Path(__file__).resolve().parents[2] / ".github" / "workbot.toml"


@dataclass(frozen=True)
class Config:
    claim_ttl_hours: float = 48.0
    reminder_hours_before: float = 12.0
    stale_lock_minutes: float = 10.0
    claimer_min_role: str = "write"
    approver_min_role: str = "maintain"
    status_context: str = "horizon/dependencies"
    agent_logins: tuple[str, ...] = ()  # GitHub App bot logins allowed to own work, e.g. "horizon-agent[bot]"
    # A work item is claimable only once it is on the roadmap: a backlog entry's `roadmap:<key>`
    # marker in its body and a milestone (docs/03-engineering/work-management.md §2).
    require_roadmap: bool = True
    # Risk tiers (docs/03-engineering/ai-workflow.md §3). The [tiers] table of workbot.toml overrides these.
    approval_context: str = "horizon/approval"
    plan_label: str = "plan:approved"
    tier3_paths: tuple[str, ...] = (
        "infra/**", ".github/**", "tools/**", "AGENTS.md", "CLAUDE.md", "**/CLAUDE.md", ".claude/**",
        "docs/00-product/**", "docs/01-architecture/**", "docs/02-adr/**", "backend/src/horizon/core/**",
        ".gitleaks.toml", "SECURITY.md", "CONTRIBUTING.md", "LICENSE")
    tier1_paths: tuple[str, ...] = (
        "docs/03-engineering/**", "docs/04-operations/**", "docs/glossary.md", "README.md", "backend/tests/**")
    tier3_areas: tuple[str, ...] = ("security", "infra")
    # Files inside ONE module's internals (no api.py, http/, workflows/) count as Tier 1.
    single_module_tier1: str = r"^backend/src/horizon/modules/(?P<module>[^/]+)/(domain|application|infrastructure|tests)/"

    @classmethod
    def load(cls, path: Path = CONFIG_PATH) -> "Config":
        if not path.exists():
            return cls()
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        raw = {**data.get("workbot", {}), **data.get("tiers", {})}
        known = {k: tuple(v) if isinstance(v, list) else v for k, v in raw.items() if k in cls.__dataclass_fields__}
        return cls(**known)


WORK_LABEL = "kind:work"
VERIFIED_LABEL = "evidence:verified"
AGENT_LABEL = "agent-authored"
NO_ISSUE_LABEL = "governance:no-issue"
STATUS = {
    "blocked": "status:blocked",
    "ready": "status:ready",
    "claimed": "status:claimed",
    "in_progress": "status:in-progress",
    "in_review": "status:in-review",
}
STATUS_BY_LABEL = {v: k for k, v in STATUS.items()}
ROLE_RANK = {"none": 0, "read": 1, "triage": 2, "write": 3, "maintain": 4, "admin": 5}
EVIDENCE_KINDS = ("merged-pr", "workflow-run", "acceptance")
BOT_LOGINS = {"github-actions[bot]", "github-actions"}
# The robots' own jobs, by their workflow: workbot's and the merge robot's. Their check runs are bookkeeping, not
# evidence: one merge starts runs of both whose checks land on the PR head while the issues run reads it.
ROBOT_JOBS = {".github/workflows/workbot.yml": "handle", ".github/workflows/merge-when-ready.yml": "merge"}
CI_WORKFLOW = ".github/workflows/ci.yml"  # a push to main runs every one of its jobs (tools/ci_scope.py)
CLOSING_MINUTES = 30  # the sweep leaves an item closed this recently to the run that its closing started

CARD_MARK = "<!-- workbot:card "
REMINDER_MARK = "<!-- workbot:reminder "


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def parse_time(value: str) -> dt.datetime:
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


def fmt_time(value: dt.datetime) -> str:
    return value.astimezone(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def iso(value: dt.datetime) -> str:
    return value.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------- #
# GitHub REST / GraphQL client
# --------------------------------------------------------------------------- #


class GitHubError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.message = message


READ_AGAIN_AFTER = (1, 3, 9)  # seconds


class GitHub:
    """Minimal GitHub API client (urllib only)."""

    def __init__(self, token: str, repo: str, api: str = "https://api.github.com") -> None:
        self.token = token
        self.repo = repo
        self.api = api.rstrip("/")
        self.owner, self.name = repo.split("/", 1)

    def request(self, method: str, path: str, body: Any = None) -> Any:
        url = path if path.startswith("http") else f"{self.api}{path}"
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self.token}")
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        req.add_header("User-Agent", "horizon-workbot")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode(errors="replace")
            try:
                message = json.loads(raw).get("message", raw)
            except json.JSONDecodeError:
                message = raw
            raise GitHubError(exc.code, message) from None

    def get(self, path: str) -> Any:
        """Read, and try again when GitHub itself fails (5xx), as it does now and then. Writes are not repeated:
        one that GitHub answered with an error may have happened."""
        for wait in READ_AGAIN_AFTER:
            try:
                return self.request("GET", path)
            except GitHubError as exc:
                if exc.status < 500:
                    raise
            time.sleep(wait)
        return self.request("GET", path)

    def post(self, path: str, body: Any) -> Any:
        return self.request("POST", path, body)

    def patch(self, path: str, body: Any) -> Any:
        return self.request("PATCH", path, body)

    def delete(self, path: str, body: Any = None) -> Any:
        return self.request("DELETE", path, body)

    def paginate(self, path: str) -> Iterator[Any]:
        sep = "&" if "?" in path else "?"
        page = 1
        while True:
            items = self.get(f"{path}{sep}per_page=100&page={page}")
            if isinstance(items, dict):  # e.g. {"check_runs": [...]}
                items = next((v for v in items.values() if isinstance(v, list)), [])
            if not items:
                return
            yield from items
            if len(items) < 100:
                return
            page += 1

    def graphql(self, query: str, **variables: Any) -> Any:
        result = self.post("/graphql", {"query": query, "variables": variables})
        if result.get("errors"):
            raise GitHubError(200, json.dumps(result["errors"]))
        return result["data"]

    # Repository shortcuts -------------------------------------------------- #

    @property
    def r(self) -> str:
        return f"/repos/{self.repo}"

    def issue(self, number: int) -> dict:
        return self.get(f"{self.r}/issues/{number}")

    def comments(self, number: int) -> list[dict]:
        return list(self.paginate(f"{self.r}/issues/{number}/comments"))

    def comment(self, number: int, body: str) -> dict:
        return self.post(f"{self.r}/issues/{number}/comments", {"body": body})

    def edit_comment(self, comment_id: int, body: str) -> None:
        self.patch(f"{self.r}/issues/comments/{comment_id}", {"body": body})

    def react(self, comment_id: int, content: str) -> None:
        try:
            self.post(f"{self.r}/issues/comments/{comment_id}/reactions", {"content": content})
        except GitHubError:
            pass

    def role(self, login: str, agent_logins: Iterable[str] = ()) -> str:
        if login in BOT_LOGINS:
            return "none"
        if login in agent_logins:
            return "write"  # agent apps are not collaborators; their access comes from the app installation
        try:
            data = self.get(f"{self.r}/collaborators/{urllib.parse.quote(login)}/permission")
        except GitHubError as exc:
            if exc.status == 404:
                return "none"
            raise
        return data.get("role_name") or data.get("permission") or "none"

    def default_branch(self) -> str:
        return self.get(self.r)["default_branch"]


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #

NO_RESPONSE = {"_no response_", "none", "n/a", "-", ""}


def parse_sections(body: str | None) -> dict[str, str]:
    """Split an issue-form body into ``{heading_lower: text}``."""
    sections: dict[str, str] = {}
    current: str | None = None
    lines: list[str] = []
    for line in (body or "").splitlines():
        m = re.match(r"^#{2,4}\s+(.+?)\s*$", line)
        if m:
            if current is not None:
                sections[current] = "\n".join(lines).strip()
            current, lines = m.group(1).strip().lower(), []
        elif current is not None:
            lines.append(line)
    if current is not None:
        sections[current] = "\n".join(lines).strip()
    return sections


def parse_issue_refs(text: str, repo: str) -> list[int]:
    """Issue numbers referenced as ``#12`` or full URLs to this repository."""
    if text.strip().lower() in NO_RESPONSE:
        return []
    numbers = [int(n) for n in re.findall(r"(?<![\w/])#(\d+)\b", text)]
    url = re.escape(f"https://github.com/{repo}/issues/")
    numbers += [int(n) for n in re.findall(url + r"(\d+)", text)]
    seen: list[int] = []
    for n in numbers:
        if n not in seen:
            seen.append(n)
    return seen


def prerequisites_of(issue: dict, repo: str) -> list[int]:
    text = parse_sections(issue.get("body")).get("prerequisites", "")
    return [n for n in parse_issue_refs(text, repo) if n != issue["number"]]


def evidence_of(issue: dict) -> tuple[str, str]:
    sections = parse_sections(issue.get("body"))
    kind = sections.get("completion evidence", "merged-pr").strip().lower()
    kind = kind.split()[0] if kind else "merged-pr"
    if kind not in EVIDENCE_KINDS:
        kind = "merged-pr"
    details = sections.get("evidence details", "")
    return kind, "" if details.strip().lower() in NO_RESPONSE else details


def command_of(body: str) -> tuple[str, str] | None:
    """Return ``(command, rest)`` when the comment starts with a slash command."""
    stripped = (body or "").lstrip()
    m = re.match(r"^/(claim|update|start|release|accept|evidence|recheck)\b(.*)", stripped, re.S)
    if not m:
        return None
    return m.group(1), m.group(2).strip()


UPDATE_FIELDS = ("changed", "next", "blockers")
LINK_RE = re.compile(r"(https?://\S+|(?<![\w/])#\d+\b)")


@dataclass
class UpdateCheck:
    ok: bool
    fields: dict[str, str]
    problems: list[str]


def validate_update(text: str) -> UpdateCheck:
    """Check a ``/update`` comment for Changed / Next / Blockers and a link.

    Accepted forms per field: ``Changed: text``, ``**Changed:** text``,
    ``- Changed: text`` or a ``### Changed`` heading followed by text.
    """
    fields: dict[str, list[str]] = {}
    current: str | None = None
    names = "changed|next|blockers|links"
    heading_re = re.compile(rf"^\s*#{{1,6}}\s*({names})\s*:?\s*$", re.I)
    label_re = re.compile(rf"^\s*(?:[-*]\s+)?(?:\*\*)?({names})(?:\*\*)?\s*:\s*(?:\*\*)?\s*(.*)$", re.I)
    for line in text.splitlines():
        if line.strip().startswith("/update"):
            line = line.strip()[len("/update"):]
            if not line.strip():
                continue
        h = heading_re.match(line)
        m = label_re.match(line)
        if h:
            current = h.group(1).lower()
            fields.setdefault(current, [])
        elif m:
            current = m.group(1).lower()
            fields.setdefault(current, [])
            if m.group(2).strip():
                fields[current].append(m.group(2).strip())
        elif current is not None and line.strip():
            fields[current].append(line.strip())
    joined = {k: " ".join(v).strip() for k, v in fields.items()}
    problems: list[str] = []
    if len(joined.get("changed", "")) < 15:
        problems.append("**Changed** must say what changed since the last update (at least a sentence).")
    if not joined.get("next"):
        problems.append("**Next** must say what you will do next.")
    if not joined.get("blockers"):
        problems.append("**Blockers** must list blockers, or say `None`.")
    if not LINK_RE.search(text.replace("/update", "", 1)):
        problems.append("Add at least one link to the work: a PR, commit, branch, run or issue (`#123` or a URL).")
    return UpdateCheck(not problems, joined, problems)


# --------------------------------------------------------------------------- #
# Domain helpers
# --------------------------------------------------------------------------- #


def labels_of(issue: dict) -> set[str]:
    return {lbl["name"] if isinstance(lbl, dict) else lbl for lbl in issue.get("labels", [])}


def is_work_item(issue: dict) -> bool:
    return WORK_LABEL in labels_of(issue) and "pull_request" not in issue


ROADMAP_MARK_RE = re.compile(r"<!-- roadmap:([\w-]+) -->")


def roadmap_key_of(issue: dict) -> str | None:
    m = ROADMAP_MARK_RE.search(issue.get("body") or "")
    return m.group(1) if m else None


def roadmap_gaps(issue: dict) -> list[str]:
    """What a work item lacks to be on the roadmap: its backlog entry's marker, its milestone, or both."""
    gaps = []
    if not roadmap_key_of(issue):
        gaps.append("backlog entry (the `<!-- roadmap:<key> -->` marker in the body)")
    if not issue.get("milestone"):
        gaps.append("milestone")
    return gaps


def role_at_least(role: str, minimum: str) -> bool:
    return ROLE_RANK.get(role, 0) >= ROLE_RANK.get(minimum, 99)


def glob_regex(pattern: str) -> re.Pattern[str]:
    """Compile a path glob: ``**/`` any directories, ``**`` anything, ``*`` within one segment."""
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif pattern.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pattern[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif pattern[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    return re.compile(out + r"\Z")


def change_tier(paths: Iterable[str], cfg: Config) -> tuple[int, list[str]]:
    """Risk tier of a change set and the paths that set it: Tier 3 and Tier 1 patterns, everything else Tier 2."""
    def matches(path: str, patterns: tuple[str, ...]) -> bool:
        return any(glob_regex(p).match(path) for p in patterns)

    tiers: dict[str, int] = {}
    for path in paths:
        if matches(path, cfg.tier3_paths):
            tiers[path] = 3
        elif matches(path, cfg.tier1_paths):
            tiers[path] = 1
        else:
            tiers[path] = 2
    internal = {p: m.group("module") for p in tiers if (m := re.match(cfg.single_module_tier1, p)) and tiers[p] == 2}
    if len(set(internal.values())) == 1:
        tiers.update({p: 1 for p in internal})
    top = max(tiers.values(), default=1)
    return top, sorted(p for p, t in tiers.items() if t == top)


@dataclass
class Claim:
    owner: str
    claimed_at: dt.datetime
    sha: str
    by: str = ""

    def as_message(self) -> str:
        return json.dumps({"owner": self.owner, "claimed_at": iso(self.claimed_at), "by": self.by})


@dataclass
class Prereq:
    number: int
    title: str
    satisfied: bool
    reason: str


@dataclass
class Bot:
    gh: GitHub
    cfg: Config = field(default_factory=Config)
    clock: dt.datetime | None = None  # simulated "now" for verification runs
    dry_run: bool = False
    log: list[str] = field(default_factory=list)

    # ---- time ---------------------------------------------------------- #

    def now(self) -> dt.datetime:
        return self.clock or now_utc()

    def say(self, msg: str) -> None:
        self.log.append(msg)
        print(msg)

    # ---- locks --------------------------------------------------------- #

    def lock_ref(self, number: int) -> str:
        return f"claims/issue-{number}"

    def read_claim(self, number: int) -> Claim | None:
        try:
            ref = self.gh.get(f"{self.gh.r}/git/ref/{self.lock_ref(number)}")
        except GitHubError as exc:
            if exc.status == 404:
                return None
            raise
        sha = ref["object"]["sha"]
        commit = self.gh.get(f"{self.gh.r}/git/commits/{sha}")
        try:
            data = json.loads(commit["message"])
            return Claim(data["owner"], parse_time(data["claimed_at"]), sha, data.get("by", ""))
        except (ValueError, KeyError):
            return Claim("unknown", parse_time(commit["committer"]["date"]), sha)

    def try_lock(self, number: int, owner: str, by: str) -> tuple[bool, Claim | None]:
        """Atomically create the claim ref. Returns ``(won, current_claim)``."""
        claim = Claim(owner, self.now(), "", by)
        # GitHub refuses empty trees: the lock commit carries the claim as a small file too.
        tree = self.gh.post(f"{self.gh.r}/git/trees", {"tree": [
            {"path": "claim.json", "mode": "100644", "type": "blob", "content": claim.as_message() + "\n"}]})["sha"]
        commit = self.gh.post(
            f"{self.gh.r}/git/commits",
            {"message": claim.as_message(), "tree": tree, "parents": []},
        )
        claim.sha = commit["sha"]
        try:
            self.gh.post(f"{self.gh.r}/git/refs", {"ref": f"refs/{self.lock_ref(number)}", "sha": claim.sha})
            return True, claim
        except GitHubError as exc:
            if exc.status == 422 and "already exists" in exc.message.lower():
                return False, self.read_claim(number)
            raise

    def drop_lock(self, number: int) -> None:
        try:
            self.gh.delete(f"{self.gh.r}/git/refs/{self.lock_ref(number)}")
        except GitHubError as exc:
            if exc.status not in (404, 422):
                raise

    # ---- prerequisites ------------------------------------------------- #

    def prereq_status(self, number: int) -> Prereq:
        try:
            issue = self.gh.issue(number)
        except GitHubError as exc:
            if exc.status == 404:
                return Prereq(number, "(missing)", False, "does not exist")
            raise
        title = issue.get("title", "")
        if issue["state"] != "closed":
            return Prereq(number, title, False, "still open")
        if issue.get("state_reason") == "not_planned":
            return Prereq(number, title, False, "closed as not planned")
        if VERIFIED_LABEL not in labels_of(issue):
            return Prereq(number, title, False, "closed without verified evidence")
        return Prereq(number, title, True, "done, evidence verified")

    def prereqs(self, issue: dict) -> list[Prereq]:
        return [self.prereq_status(n) for n in prerequisites_of(issue, self.gh.repo)]

    @staticmethod
    def unmet(prereqs: Iterable[Prereq]) -> list[Prereq]:
        return [p for p in prereqs if not p.satisfied]

    @staticmethod
    def prereq_lines(prereqs: Iterable[Prereq]) -> str:
        return "\n".join(f"- {'✅' if p.satisfied else '⛔'} #{p.number} — {p.reason}" for p in prereqs) or "- none"

    # ---- statuses ------------------------------------------------------ #

    def linked_open_prs(self, number: int) -> list[dict]:
        q = """query($o:String!,$n:String!,$i:Int!){repository(owner:$o,name:$n){issue(number:$i){
               closedByPullRequestsReferences(first:20,includeClosedPrs:false){nodes{number isDraft author{login} headRefOid url}}}}}"""
        data = self.gh.graphql(q, o=self.gh.owner, n=self.gh.name, i=number)
        return data["repository"]["issue"]["closedByPullRequestsReferences"]["nodes"]

    def reopened_by_workbot(self, issue: dict) -> bool:
        """Whether an open issue is open because workbot found no evidence, and not because a person wants it so."""
        if issue["state"] != "open" or issue.get("state_reason") != "reopened":
            return False
        events = self.gh.paginate(f"{self.gh.r}/issues/{issue['number']}/events")
        by = [((e.get("actor") or {}).get("login")) for e in events if e["event"] == "reopened"]
        return bool(by) and by[-1] in BOT_LOGINS

    def waits_for_evidence(self, issue: dict) -> bool:
        """Whether the work of an open issue is merged, and only its evidence or a maintainer's `/accept` is missing."""
        if not self.reopened_by_workbot(issue):
            return False
        q = """query($o:String!,$n:String!,$i:Int!){repository(owner:$o,name:$n){issue(number:$i){
               closedByPullRequestsReferences(first:20,includeClosedPrs:true){nodes{merged}}}}}"""
        found = self.gh.graphql(q, o=self.gh.owner, n=self.gh.name, i=issue["number"])["repository"]["issue"]
        return any(pr["merged"] for pr in found["closedByPullRequestsReferences"]["nodes"])

    def desired_status(self, issue: dict, claim: Claim | None, unmet: list[Prereq]) -> str | None:
        if issue["state"] == "closed":
            return None
        current = {STATUS_BY_LABEL[l] for l in labels_of(issue) if l in STATUS_BY_LABEL}
        if claim:
            if any(not pr["isDraft"] for pr in self.linked_open_prs(issue["number"])):
                return "in_review"
            if "in_progress" in current and not unmet:
                return "in_progress"
            return "claimed"
        if self.waits_for_evidence(issue):
            return "in_review"
        return "blocked" if unmet else "ready"

    def set_status(self, issue: dict, status: str | None) -> None:
        number = issue["number"]
        have = labels_of(issue)
        want = STATUS.get(status) if status else None
        for label in have & set(STATUS.values()):
            if label != want and not self.dry_run:
                try:
                    self.gh.delete(f"{self.gh.r}/issues/{number}/labels/{urllib.parse.quote(label)}")
                except GitHubError as exc:
                    if exc.status != 404:
                        raise
        if want and want not in have and not self.dry_run:
            self.gh.post(f"{self.gh.r}/issues/{number}/labels", {"labels": [want]})
        issue["labels"] = [{"name": l} for l in sorted(have) if l not in STATUS.values()] + ([{"name": want}] if want else [])

    def refresh(self, number: int) -> str | None:
        """Recompute and apply the status label of one issue."""
        issue = self.gh.issue(number)
        if not is_work_item(issue):
            return None
        claim = self.read_claim(number)
        status = self.desired_status(issue, claim, self.unmet(self.prereqs(issue)))
        self.set_status(issue, status)
        self.sync_native_dependencies(issue)
        return status

    def sync_native_dependencies(self, issue: dict) -> None:
        """Mirror body prerequisites into GitHub's native 'blocked by' links (best effort)."""
        wanted = set(prerequisites_of(issue, self.gh.repo))
        base = f"{self.gh.r}/issues/{issue['number']}/dependencies/blocked_by"
        try:
            existing = {i["number"]: i["id"] for i in self.gh.get(base)}
        except GitHubError:
            return  # feature unavailable: the body stays the source of truth
        for n in wanted - existing.keys():
            try:
                self.gh.post(base, {"issue_id": self.gh.issue(n)["id"]})
            except GitHubError as exc:
                self.say(f"native dependency #{issue['number']} <- #{n} not created: {exc}")
        for n in existing.keys() - wanted:
            try:
                self.gh.delete(f"{base}/{existing[n]}")
            except GitHubError as exc:
                self.say(f"native dependency #{issue['number']} <- #{n} not removed: {exc}")

    # ---- claim card ----------------------------------------------------- #

    def last_valid_update(self, number: int, claim: Claim, comments: list[dict] | None = None) -> dict | None:
        latest = None
        for c in comments if comments is not None else self.gh.comments(number):
            if c["user"]["login"] != claim.owner or parse_time(c["created_at"]) < claim.claimed_at:
                continue
            cmd = command_of(c["body"])
            if cmd and cmd[0] == "update" and validate_update(c["body"]).ok:
                latest = c
        return latest

    def deadline(self, claim: Claim, last_update: dict | None) -> dt.datetime:
        start = claim.claimed_at
        if last_update:
            start = max(start, parse_time(last_update["created_at"]))
        return start + dt.timedelta(hours=self.cfg.claim_ttl_hours)

    def card_body(self, number: int, claim: Claim, last_update: dict | None, state: str = "active", note: str = "") -> str:
        deadline = self.deadline(claim, last_update)
        meta = {
            "issue": number,
            "claim": claim.sha,
            "owner": claim.owner,
            "claimed_at": iso(claim.claimed_at),
            "last_update": iso(parse_time(last_update["created_at"])) if last_update else None,
            "deadline": iso(deadline),
            "state": state,
        }
        upd = f"[{fmt_time(parse_time(last_update['created_at']))}]({last_update['html_url']})" if last_update else "none yet"
        head = {"active": f"**Claimed by @{claim.owner}**", "released": f"**Claim by @{claim.owner} released**",
                "expired": f"**Claim by @{claim.owner} expired**", "done": f"**Done — claim by @{claim.owner} closed**"}[state]
        lines = [
            f"{CARD_MARK}{json.dumps(meta)} -->",
            f"{head}",
            "",
            "| | |",
            "|---|---|",
            f"| Owner | @{claim.owner}{' (assigned by @' + claim.by + ')' if claim.by and claim.by != claim.owner else ''} |",
            f"| Claimed | {fmt_time(claim.claimed_at)} |",
            f"| Last progress update | {upd} |",
            f"| Deadline | {fmt_time(deadline)} — {self.cfg.claim_ttl_hours:g} h after the last update |",
        ]
        if note:
            lines += ["", note]
        if state == "active":
            lines += [
                "",
                "Keep the claim by posting a progress update before the deadline:",
                "```",
                "/update",
                "Changed: <what changed since the last update>",
                "Next: <what you will do next>",
                "Blockers: <blockers, or None>",
                "Links: <PR, commit, branch or run>",
                "```",
                "`/start` moves the issue to In Progress · `/release <reason>` gives it back.",
            ]
        return "\n".join(lines)

    def find_card(self, comments: list[dict], claim_sha: str) -> dict | None:
        for c in reversed(comments):
            if c["user"]["login"] in BOT_LOGINS and c["body"].startswith(CARD_MARK) and claim_sha in c["body"]:
                return c
        return None

    def write_card(self, number: int, claim: Claim, state: str = "active", note: str = "",
                   comments: list[dict] | None = None) -> None:
        comments = comments if comments is not None else self.gh.comments(number)
        body = self.card_body(number, claim, self.last_valid_update(number, claim, comments), state, note)
        card = self.find_card(comments, claim.sha)
        if self.dry_run:
            return
        if card:
            self.gh.edit_comment(card["id"], body)
        else:
            self.gh.comment(number, body)

    # ---- commands ------------------------------------------------------- #

    def cmd_claim(self, issue: dict, actor: str, args: str, comment: dict | None) -> None:
        number = issue["number"]
        target = actor
        m = re.match(r"@([\w-]+(?:\[bot\])?)", args)
        if m and m.group(1).lower() != actor.lower():
            if not role_at_least(self.gh.role(actor), self.cfg.approver_min_role):
                self.reply(number, comment, f"@{actor} only maintainers can claim an issue on someone else's behalf.")
                return
            target = m.group(1)
        if issue["state"] != "open" or not is_work_item(issue):
            self.reply(number, comment, f"@{actor} only open issues labelled `{WORK_LABEL}` can be claimed.")
            return
        if not role_at_least(self.gh.role(target, self.cfg.agent_logins), self.cfg.claimer_min_role):
            self.reply(number, comment, f"@{actor} @{target} needs at least `{self.cfg.claimer_min_role}` access to own an issue.")
            return
        gaps = roadmap_gaps(issue) if self.cfg.require_roadmap else []
        if gaps:
            self.reply(
                number, comment,
                f"@{actor} this issue is **not on the roadmap** yet: it has no {' and no '.join(gaps)}. "
                "Add an entry with a key and a milestone as `.github/roadmap/backlog/items/<key>.toml`, then put the "
                "issue in that milestone and add the marker to its body (or run `tools/governance/sync_roadmap.py`). "
                "See docs/03-engineering/work-management.md §2. Claim it again once it is mapped.",
                reaction="-1")
            return
        prereqs = self.prereqs(issue)
        unmet = self.unmet(prereqs)
        if unmet:
            self.set_status(issue, "blocked")
            self.reply(number, comment, f"@{actor} this issue is **blocked**. It can be claimed once every prerequisite is done with verified evidence:\n\n{self.prereq_lines(prereqs)}", reaction="-1")
            return
        won, current = self.try_lock(number, target, actor)
        if not won and current and self.is_stale(issue, current):
            self.say(f"#{number}: removing stale lock held by {current.owner}")
            self.drop_lock(number)
            won, current = self.try_lock(number, target, actor)
        if not won:
            holder = current.owner if current else "someone else"
            if holder == target:
                self.reply(number, comment, f"@{actor} this issue is already claimed by @{target}.", reaction="eyes")
            else:
                dl = self.deadline(current, self.last_valid_update(number, current)) if current else None
                tail = f" The claim is held until {fmt_time(dl)} unless it is updated." if dl else ""
                self.reply(number, comment, f"@{actor} this issue is already claimed by @{holder}.{tail}", reaction="-1")
            return
        assert current is not None
        self.gh.patch(f"{self.gh.r}/issues/{number}", {"assignees": [target]})
        self.set_status(issue, "claimed")
        if comment:
            self.gh.react(comment["id"], "+1")
        self.write_card(number, current)
        self.refresh_prs_for_issue(number)

    def is_stale(self, issue: dict, claim: Claim) -> bool:
        assignees = {a["login"] for a in issue.get("assignees", [])}
        age = self.now() - claim.claimed_at
        return claim.owner not in assignees and age > dt.timedelta(minutes=self.cfg.stale_lock_minutes)

    def cmd_update(self, issue: dict, actor: str, comment: dict) -> None:
        number = issue["number"]
        claim = self.read_claim(number)
        if not claim or claim.owner != actor:
            self.reply(number, comment, f"@{actor} only the current owner's updates reset the claim deadline.")
            return
        check = validate_update(comment["body"])
        if not check.ok:
            problems = "\n".join(f"- {p}" for p in check.problems)
            self.reply(number, comment, f"@{actor} this update was **not** accepted, so the deadline did not move:\n\n{problems}", reaction="confused")
            return
        self.gh.react(comment["id"], "+1")
        self.write_card(number, claim)

    def cmd_start(self, issue: dict, actor: str, comment: dict | None) -> None:
        number = issue["number"]
        claim = self.read_claim(number)
        if not claim:
            self.reply(number, comment, f"@{actor} claim the issue with `/claim` before starting it.")
            return
        if claim.owner != actor and not role_at_least(self.gh.role(actor), self.cfg.approver_min_role):
            self.reply(number, comment, f"@{actor} only the owner (@{claim.owner}) or a maintainer can start this issue.")
            return
        prereqs = self.prereqs(issue)
        if self.unmet(prereqs):
            self.reply(number, comment, f"@{actor} cannot move to In Progress: prerequisites are not done.\n\n{self.prereq_lines(prereqs)}", reaction="-1")
            return
        # An open, non-draft PR keeps the issue In Review; /start only matters before that.
        in_review = any(not pr["isDraft"] for pr in self.linked_open_prs(number))
        self.set_status(issue, "in_review" if in_review else "in_progress")
        if comment:
            self.gh.react(comment["id"], "+1")

    # ---- the work so far (tools/save_work.py) ----------------------------- #

    def saved_work(self, number: int) -> list[str]:
        """The branches that keep the work on an issue."""
        try:
            refs = self.gh.get(f"{self.gh.r}/git/matching-refs/heads/wip/{number}-")
        except GitHubError:  # a comment without them is better than a claim that never ends
            return []
        return [ref["ref"].removeprefix("refs/heads/") for ref in refs or []]

    def saved_note(self, number: int) -> str:
        names = ", ".join(
            f"[`{name}`](https://github.com/{self.gh.repo}/compare/{name})" for name in self.saved_work(number))
        return f" The work so far is on {names}: whoever claims this goes on from there." if names else ""

    def drop_saved_work(self, number: int) -> None:
        for name in self.saved_work(number) if not self.dry_run else []:
            try:
                self.gh.delete(f"{self.gh.r}/git/refs/heads/{name}")
            except GitHubError as exc:
                self.say(f"#{number}: {name} stays: {exc}")

    def cmd_release(self, issue: dict, actor: str, reason: str, comment: dict | None) -> None:
        number = issue["number"]
        claim = self.read_claim(number)
        if not claim:
            self.reply(number, comment, f"@{actor} this issue is not claimed.")
            return
        if claim.owner != actor and not role_at_least(self.gh.role(actor), self.cfg.approver_min_role):
            self.reply(number, comment, f"@{actor} only the owner (@{claim.owner}) or a maintainer can release this claim.")
            return
        why = reason or "no reason given"
        self.release(issue, claim, state="released", note=f"Released by @{actor}: {why}.{self.saved_note(number)}")

    def release(self, issue: dict, claim: Claim, state: str, note: str) -> str | None:
        number = issue["number"]
        comments = self.gh.comments(number)
        if not self.dry_run:
            self.write_card(number, claim, state=state, note=note, comments=comments)
            self.drop_lock(number)
            if claim.owner in {a["login"] for a in issue.get("assignees", [])}:
                self.gh.delete(f"{self.gh.r}/issues/{number}/assignees", {"assignees": [claim.owner]})
        issue = self.gh.issue(number)
        status = self.desired_status(issue, None, self.unmet(self.prereqs(issue)))
        self.set_status(issue, status)
        self.refresh_prs_for_issue(number)
        return status

    def cmd_accept(self, issue: dict, actor: str, comment: dict) -> None:
        if not role_at_least(self.gh.role(actor), self.cfg.approver_min_role):
            self.reply(issue["number"], comment, f"@{actor} only maintainers can accept completion evidence.")
            return
        self.gh.react(comment["id"], "+1")
        if issue["state"] == "closed":
            self.on_closed(issue)

    def reply(self, number: int, comment: dict | None, text: str, reaction: str | None = None) -> None:
        self.say(f"#{number}: {text}")
        if self.dry_run:
            return
        if comment and reaction:
            self.gh.react(comment["id"], reaction)
        self.gh.comment(number, text)

    # ---- evidence ------------------------------------------------------- #

    def verify_evidence(self, issue: dict) -> tuple[bool, str]:
        kind, details = evidence_of(issue)
        if kind == "acceptance":
            return self.verify_acceptance(issue)
        if kind == "workflow-run":
            return self.verify_workflow_run(issue, details)
        return self.verify_merged_pr(issue)

    def verify_acceptance(self, issue: dict) -> tuple[bool, str]:
        for c in reversed(self.gh.comments(issue["number"])):
            cmd = command_of(c["body"])
            if cmd and cmd[0] == "accept" and role_at_least(self.gh.role(c["user"]["login"]), self.cfg.approver_min_role):
                return True, f"accepted by @{c['user']['login']} ({c['html_url']})"
        return False, "needs `/accept` from a maintainer (completion evidence: `acceptance`)"

    def is_robot_check_run(self, run: dict, workflow_of: dict[str, str]) -> bool:
        """Whether a check run is one of ``ROBOT_JOBS``; ``workflow_of`` caches run id -> workflow path."""
        if run.get("name") not in ROBOT_JOBS.values() or (run.get("app") or {}).get("slug") != "github-actions":
            return False
        m = re.search(r"/actions/runs/(\d+)", run.get("details_url") or "")
        if not m:
            return False
        run_id = m.group(1)
        if run_id not in workflow_of:
            try:
                workflow_of[run_id] = self.gh.get(f"{self.gh.r}/actions/runs/{run_id}").get("path", "")
            except GitHubError:
                return False  # unknown: count it, and don't cache the failure
        return ROBOT_JOBS.get(workflow_of[run_id]) == run["name"]

    def checks_green(self, sha: str) -> tuple[bool, str]:
        workflow_of: dict[str, str] = {}
        runs = [r for r in self.gh.paginate(f"{self.gh.r}/commits/{sha}/check-runs")
                if not self.is_robot_check_run(r, workflow_of)]
        bad = [r["name"] for r in runs if r["status"] != "completed" or r["conclusion"] not in ("success", "neutral", "skipped")]
        status = self.gh.get(f"{self.gh.r}/commits/{sha}/status")
        bad += [s["context"] for s in status.get("statuses", []) if s["state"] != "success"]
        if not runs and not status.get("statuses"):
            return False, "no checks ran"
        return (not bad), ("all checks green" if not bad else "failing or pending: " + ", ".join(sorted(set(bad))))

    def verify_merged_pr(self, issue: dict) -> tuple[bool, str]:
        q = """query($o:String!,$n:String!,$i:Int!){repository(owner:$o,name:$n){issue(number:$i){
               closedByPullRequestsReferences(first:20,includeClosedPrs:true){nodes{
                 number merged url headRefOid mergeCommit{oid}}}
               timelineItems(last:50,itemTypes:[CLOSED_EVENT]){nodes{... on ClosedEvent{
                 closer{__typename ... on Commit{oid}}}}}}}}"""
        found = self.gh.graphql(q, o=self.gh.owner, n=self.gh.name, i=issue["number"])["repository"]["issue"]
        merged = [n for n in found["closedByPullRequestsReferences"]["nodes"] if n["merged"]]
        reasons = []
        for pr in merged:
            ok, why = self.checks_green(pr["headRefOid"])
            if ok:
                return True, f"{pr['url']} merged with {why}"
            reasons.append(f"#{pr['number']}: {why}")
        # Merged by hand before its checks finished, or squashed in through another PR: main can still prove it.
        landed = {pr["mergeCommit"]["oid"]: pr["number"] for pr in merged if pr["mergeCommit"]}
        for event in found["timelineItems"]["nodes"]:
            closer = event["closer"] or {}
            if closer.get("__typename") == "Commit" and closer["oid"] not in landed:
                number = self.pr_merged_as(closer["oid"])
                if number:
                    landed[closer["oid"]] = number
        if not merged and not landed:
            return False, "no merged pull request closes this issue (completion evidence: `merged-pr`)"
        ok, why = self.verify_on_main(issue, landed)
        if ok:
            return True, why
        head = "merged PRs did not pass their checks — " + "; ".join(reasons) + ". " if reasons else ""
        return False, f"{head}Not proven on `{self.gh.default_branch()}` either: {why}"

    def pr_merged_as(self, sha: str) -> int | None:
        """The pull request whose merge made this commit; None for a commit that reached main in another way."""
        try:
            prs = list(self.gh.paginate(f"{self.gh.r}/commits/{sha}/pulls"))
        except GitHubError as exc:
            if exc.status in (404, 422):  # not a commit of this repository
                return None
            raise
        return next((pr["number"] for pr in prs if pr.get("merged_at") and pr.get("merge_commit_sha") == sha), None)

    def verify_on_main(self, issue: dict, landed: dict[str, int]) -> tuple[bool, str]:
        """Whether main passed the full CI with every one of the ``landed`` commits (sha -> PR number) in it.

        The merge gates still hold: a hand merge can skip them, so they are checked again here.
        """
        if not landed:
            return False, "GitHub does not say which commit the pull request was merged as"
        unmet = self.unmet(self.prereqs(issue))
        if unmet:
            return False, "prerequisites are not done: " + ", ".join(f"#{p.number} ({p.reason})" for p in unmet)
        main = self.gh.default_branch()
        # The newest one is enough: what an older green commit contains, this one contains too.
        runs = self.gh.get(f"{self.gh.r}/actions/workflows/{Path(CI_WORKFLOW).name}/runs"
                           f"?branch={main}&event=push&status=success&per_page=1")["workflow_runs"]
        run = next((r for r in runs if r["path"] == CI_WORKFLOW and r["event"] == "push" and r["head_branch"] == main
                    and r["conclusion"] == "success"), None)
        if not run:
            return False, f"no successful `ci` run of a push to `{main}`"
        green = run["head_sha"]
        reasons = []
        for sha, number in landed.items():  # every one: a later part of the work may be unapproved, or what broke main
            if self.gh.get(f"{self.gh.r}/compare/{sha}...{green}?per_page=1")["status"] not in ("ahead", "identical"):
                reasons.append(f"the newest green commit, `{green[:7]}`, does not contain `{sha[:7]}` (#{number}); "
                               f"wait for `ci` to pass on `{main}`")
                continue
            ok, lines = self.evaluate_approval({"number": number}, [issue["number"]])
            if not ok:
                reasons += [f"#{number}, merged as `{sha[:7]}`: {line}" for line in lines]
        if reasons:
            return False, "; ".join(reasons)
        commits = ", ".join(f"`{sha[:7]}` (#{number})" for sha, number in landed.items())
        return True, (f"proven on `{main}`, not by the pull request's own checks: `{main}` passed every `ci` job at "
                      f"`{green[:7]}` ({run['html_url']}), which contains {commits}")

    def verify_workflow_run(self, issue: dict, details: str) -> tuple[bool, str]:
        m = re.search(r"workflow\s*[:=]\s*([\w./-]+\.ya?ml)", details)
        if not m:
            return False, "`Evidence details` must name the workflow, e.g. `workflow: infra-staging.yml`"
        workflow = Path(m.group(1)).name
        default = self.gh.default_branch()
        since = parse_time(issue["created_at"])
        run_ids = []
        for c in self.gh.comments(issue["number"]):
            cmd = command_of(c["body"])
            if cmd and cmd[0] == "evidence":
                run_ids += re.findall(r"/actions/runs/(\d+)", cmd[1])
        candidates = [self.gh.get(f"{self.gh.r}/actions/runs/{rid}") for rid in run_ids]
        if not candidates:
            try:
                candidates = self.gh.get(f"{self.gh.r}/actions/workflows/{workflow}/runs?branch={default}&per_page=20")["workflow_runs"]
            except GitHubError:
                candidates = []
        for run in candidates:
            if (Path(run.get("path", "")).name == workflow and run["head_branch"] == default
                    and run["conclusion"] == "success" and parse_time(run["created_at"]) >= since):
                return True, f"workflow `{workflow}` succeeded on `{default}`: {run['html_url']}"
        return False, f"no successful `{workflow}` run on `{default}` since this issue was opened"

    # ---- events --------------------------------------------------------- #

    def on_closed(self, issue: dict) -> None:
        number = issue["number"]
        claim = self.read_claim(number)
        if issue.get("state_reason") == "not_planned" or not is_work_item(issue):
            if claim:
                self.release(issue, claim, "released", "Issue closed as not planned.")
            self.set_status(issue, None)
            self.refresh_dependents(number)
            return
        ok, why = self.verify_evidence(issue)
        if ok:
            self.mark_done(issue, claim, why)
        else:
            if not self.dry_run:
                self.gh.patch(f"{self.gh.r}/issues/{number}", {"state": "open"})
                try:
                    self.gh.delete(f"{self.gh.r}/issues/{number}/labels/{urllib.parse.quote(VERIFIED_LABEL)}")
                except GitHubError:
                    pass
                self.gh.comment(number, f"↩️ **Reopened: completion evidence is missing** — {why}.\n\nClose the issue again once the evidence exists (see `Completion evidence` in the description).")
            self.refresh(number)
        self.refresh_dependents(number)

    def mark_done(self, issue: dict, claim: Claim | None, why: str) -> None:
        number = issue["number"]
        if not self.dry_run:
            self.gh.post(f"{self.gh.r}/issues/{number}/labels", {"labels": [VERIFIED_LABEL]})
            if claim:
                self.write_card(number, claim, state="done", note=f"Completion evidence verified: {why}")
                self.drop_lock(number)
            self.gh.comment(number, f"✅ **Completion evidence verified** — {why}. Dependent issues are being re-evaluated.")
            self.drop_saved_work(number)
        self.set_status(issue, None)

    def on_reopened(self, issue: dict) -> None:
        number = issue["number"]
        if VERIFIED_LABEL in labels_of(issue) and not self.dry_run:
            try:
                self.gh.delete(f"{self.gh.r}/issues/{number}/labels/{urllib.parse.quote(VERIFIED_LABEL)}")
            except GitHubError:
                pass
        self.refresh(number)
        self.refresh_dependents(number)

    def on_status_label(self, issue: dict, label: str, actor: str) -> None:
        """A human changed a status label: accept valid transitions, revert the rest."""
        number = issue["number"]
        claim = self.read_claim(number)
        prereqs = self.prereqs(issue)
        unmet = self.unmet(prereqs)
        wanted = STATUS_BY_LABEL[label]
        allowed = False
        reason = ""
        if wanted == "in_progress":
            if not claim:
                reason = "the issue is not claimed — use `/claim` first"
            elif unmet:
                reason = "prerequisites are not done:\n\n" + self.prereq_lines(prereqs)
            elif claim.owner != actor and not role_at_least(self.gh.role(actor), self.cfg.approver_min_role):
                reason = f"only the owner (@{claim.owner}) or a maintainer can start it"
            else:
                allowed = True
        computed = self.desired_status(issue, claim, unmet) if not allowed else "in_progress"
        if not allowed and computed != wanted and not reason:
            reason = f"status labels are managed by the workbot; the computed status is `{STATUS[computed] if computed else 'none'}`"
        self.set_status(issue, computed)
        if not allowed and computed != wanted:
            self.reply(number, None, f"@{actor} `{label}` was reverted: {reason}.")

    def on_assigned(self, issue: dict, assignee: str, actor: str) -> None:
        claim = self.read_claim(issue["number"])
        if claim and claim.owner == assignee:
            return
        self.gh.delete(f"{self.gh.r}/issues/{issue['number']}/assignees", {"assignees": [assignee]})
        owner = f"It is owned by @{claim.owner}." if claim else "Use `/claim` (or a maintainer's `/claim @user`)."
        self.reply(issue["number"], None, f"@{actor} assignment of @{assignee} was reverted: an issue has one owner, set by claiming. {owner}")

    def on_unassigned(self, issue: dict, assignee: str, actor: str) -> None:
        claim = self.read_claim(issue["number"])
        if not claim or claim.owner != assignee or issue["state"] != "open":
            return
        if actor == assignee or role_at_least(self.gh.role(actor), self.cfg.approver_min_role):
            self.release(issue, claim, "released", f"Released by @{actor} (unassigned).")
        else:
            self.gh.post(f"{self.gh.r}/issues/{issue['number']}/assignees", {"assignees": [assignee]})
            self.reply(issue["number"], None, f"@{actor} only the owner or a maintainer can remove the owner. Use `/release`.")

    def refresh_dependents(self, number: int) -> None:
        for issue in self.gh.paginate(f"{self.gh.r}/issues?state=open&labels={urllib.parse.quote(WORK_LABEL)}"):
            if "pull_request" in issue or number not in prerequisites_of(issue, self.gh.repo):
                continue
            status = self.refresh(issue["number"])
            self.say(f"dependent #{issue['number']} -> {status}")
            self.refresh_prs_for_issue(issue["number"])

    # ---- pull requests -------------------------------------------------- #

    def refresh_prs_for_issue(self, number: int) -> None:
        for pr in self.linked_open_prs(number):
            self.gate_pr(pr["number"])

    def pr_linked_issues(self, pr_number: int) -> list[int]:
        q = """query($o:String!,$n:String!,$p:Int!){repository(owner:$o,name:$n){pullRequest(number:$p){
               closingIssuesReferences(first:20){nodes{number}}}}}"""
        nodes = self.gh.graphql(q, o=self.gh.owner, n=self.gh.name, p=pr_number)["repository"]["pullRequest"][
            "closingIssuesReferences"]["nodes"]
        return [n["number"] for n in nodes]

    def exemption_valid(self, pr: dict) -> bool:
        if NO_ISSUE_LABEL not in labels_of(pr):
            return False
        events = list(self.gh.paginate(f"{self.gh.r}/issues/{pr['number']}/events"))
        for ev in reversed(events):
            if ev.get("event") == "labeled" and ev.get("label", {}).get("name") == NO_ISSUE_LABEL:
                return role_at_least(self.gh.role(ev["actor"]["login"]), self.cfg.approver_min_role)
        return False

    def plan_approved(self, number: int) -> tuple[bool, str]:
        """The plan label is on the issue and was last applied by a maintainer."""
        if self.cfg.plan_label not in labels_of(self.gh.issue(number)):
            return False, f"needs `{self.cfg.plan_label}` from a maintainer"
        events = list(self.gh.paginate(f"{self.gh.r}/issues/{number}/events"))
        for ev in reversed(events):
            if ev.get("event") == "labeled" and ev.get("label", {}).get("name") == self.cfg.plan_label:
                who = ev["actor"]["login"]
                if role_at_least(self.gh.role(who, self.cfg.agent_logins), self.cfg.approver_min_role):
                    return True, f"plan approved by @{who}"
                return False, f"`{self.cfg.plan_label}` was applied by @{who}, who is not a maintainer"
        return False, f"`{self.cfg.plan_label}` has no recorded maintainer label event"

    def evaluate_approval(self, pr: dict, linked: list[int]) -> tuple[bool, list[str]]:
        files = list(self.gh.paginate(f"{self.gh.r}/pulls/{pr['number']}/files"))
        paths = {f["filename"] for f in files} | {f["previous_filename"] for f in files if f.get("previous_filename")}
        tier, why = change_tier(paths, self.cfg)
        shown = ", ".join(why[:3]) + (" …" if len(why) > 3 else "")
        if not linked:
            if self.exemption_valid(pr):
                return True, [f"Tier {tier} ({shown}); no work item, exempted by a maintainer."]
            return False, [f"Tier {tier} ({shown}); no linked work item to carry the approval."]
        ok, lines = True, []
        for n in linked:
            issue = self.gh.issue(n)
            area = next((lb.split(":", 1)[1] for lb in labels_of(issue) if lb.startswith("area:")), "")
            need = max(tier, 3 if area in self.cfg.tier3_areas else 1)
            reason = f"area:{area}" if need > tier else shown
            if need < 2:
                lines.append(f"#{n}: Tier 1 ({reason}), no plan approval needed.")
                continue
            approved, note = self.plan_approved(n)
            ok &= approved
            lines.append(f"#{n}: Tier {need} ({reason}), {note}.")
        return ok, lines

    def evaluate_pr(self, pr: dict) -> tuple[bool, list[str]]:
        author = pr["user"]["login"]
        linked = self.pr_linked_issues(pr["number"])
        lines: list[str] = []
        ok = True
        if not linked:
            if self.exemption_valid(pr):
                return True, [f"No linked issue: exempted by a maintainer (`{NO_ISSUE_LABEL}`)."]
            return False, ["Link the work item with a closing keyword in the description, e.g. `Closes #123`."]
        for n in linked:
            issue = self.gh.issue(n)
            if not is_work_item(issue):
                ok = False
                lines.append(f"#{n}: not a work item (`{WORK_LABEL}` missing).")
                continue
            claim = self.read_claim(n)
            if not claim:
                ok = False
                lines.append(f"#{n}: not claimed. Claim it with `/claim` before opening the PR.")
            elif claim.owner != author:
                ok = False
                lines.append(f"#{n}: claimed by @{claim.owner}, but this PR is by @{author}.")
            unmet = self.unmet(self.prereqs(issue))
            if unmet:
                ok = False
                lines += [f"#{n}: prerequisite #{p.number} {p.reason}." for p in unmet]
            if claim and claim.owner == author and not unmet:
                lines.append(f"#{n}: claimed by @{author}, prerequisites done.")
        return ok, lines

    def gate_pr(self, pr_number: int) -> bool:
        pr = self.gh.get(f"{self.gh.r}/pulls/{pr_number}")
        if pr["state"] != "open":
            return True
        ok, lines = self.evaluate_pr(pr)
        approved, approval_lines = self.evaluate_approval(pr, self.pr_linked_issues(pr_number))
        for context, passed, text in ((self.cfg.status_context, ok, lines),
                                      (self.cfg.approval_context, approved, approval_lines)):
            description = ("Ready: " if passed else "Blocked: ") + "; ".join(text)
            self.say(f"PR #{pr_number} {context}: {description}")
            if not self.dry_run:
                self.gh.post(f"{self.gh.r}/statuses/{pr['head']['sha']}", {
                    "state": "success" if passed else "failure",
                    "context": context,
                    "description": description[:139],
                    "target_url": pr["html_url"],
                })
        if not self.dry_run:
            login = pr["user"]["login"]
            if pr["user"]["type"] == "Bot" or login.endswith("[bot]") or login in self.cfg.agent_logins:
                self.gh.post(f"{self.gh.r}/issues/{pr_number}/labels", {"labels": [AGENT_LABEL]})
        for n in self.pr_linked_issues(pr_number):
            issue = self.gh.issue(n)
            if is_work_item(issue) and issue["state"] == "open":
                self.set_status(issue, self.desired_status(issue, self.read_claim(n), self.unmet(self.prereqs(issue))))
        return ok

    # ---- sweep ---------------------------------------------------------- #

    def unsettled(self, only: int | None = None) -> list[dict]:
        """The items whose evidence was missing when it was read, and those that were closed while workbot did not run."""
        if only:
            listed = [self.gh.issue(only)]
        else:
            listed = list(self.gh.paginate(f"{self.gh.r}/issues?state=all&labels={urllib.parse.quote(WORK_LABEL)}"))
        found = []
        for issue in listed:
            if "pull_request" in issue or not is_work_item(issue):
                continue
            if issue["state"] == "open":
                if self.reopened_by_workbot(issue):
                    found.append(issue)
            elif VERIFIED_LABEL not in labels_of(issue) and issue.get("state_reason") != "not_planned":
                closed = issue.get("closed_at")
                if not closed or self.now() - parse_time(closed) > dt.timedelta(minutes=CLOSING_MINUTES):
                    found.append(issue)
        return found

    def read_evidence_again(self, only: int | None = None) -> None:
        """Settle what one reading at closing left open. An open item is closed once its evidence exists, and nothing is
        said while it does not. A closed one is verified, or reopened with the reason, as at closing."""
        left = {issue["number"] for issue in self.unsettled(only)}
        proven = True
        while proven:  # what one item proves may be the prerequisite that another one waited for
            proven = False
            for number in sorted(left):
                issue = self.gh.issue(number)
                if VERIFIED_LABEL in labels_of(issue) and issue["state"] == "closed":  # settled meanwhile
                    left.discard(number)
                    continue
                try:
                    ok, why = self.verify_evidence(issue)
                except GitHubError as exc:  # one that cannot be read does not stop the sweep
                    self.say(f"#{number}: evidence not read: {exc}")
                    left.discard(number)
                    continue
                self.say(f"#{number}: {'verified' if ok else 'not verified'}: {why}")
                if not ok:
                    continue
                proven = proven or not self.dry_run
                left.discard(number)
                claim = self.read_claim(number)
                if issue["state"] == "open" and not self.dry_run:
                    self.gh.patch(f"{self.gh.r}/issues/{number}", {"state": "closed", "state_reason": "completed"})
                    issue = self.gh.issue(number)
                self.mark_done(issue, claim, why)
                self.refresh_dependents(number)
        for number in sorted(left):
            issue = self.gh.issue(number)
            if issue["state"] == "closed":
                self.on_closed(issue)

    def sweep(self, only: int | None = None) -> None:
        self.read_evidence_again(only)
        simulated = f" (simulated time {fmt_time(self.now())})" if self.clock else ""
        issues = [self.gh.issue(only)] if only else list(
            self.gh.paginate(f"{self.gh.r}/issues?state=open&labels={urllib.parse.quote(WORK_LABEL)}"))
        for issue in issues:
            if "pull_request" in issue or issue["state"] != "open":
                continue
            number = issue["number"]
            claim = self.read_claim(number)
            if not claim:
                self.set_status(issue, self.desired_status(issue, None, self.unmet(self.prereqs(issue))))
                continue
            if self.is_stale(issue, claim) and not issue.get("assignees"):
                self.say(f"#{number}: stale lock from @{claim.owner} removed")
                self.drop_lock(number)
                continue
            comments = self.gh.comments(number)
            last = self.last_valid_update(number, claim, comments)
            deadline = self.deadline(claim, last)
            now = self.now()
            if now >= deadline:
                since = fmt_time(parse_time(last["created_at"])) if last else f"the claim at {fmt_time(claim.claimed_at)}"
                status = self.release(issue, claim, "expired",
                                      f"Expired at {fmt_time(deadline)}: no progress update since {since}{simulated}.")
                back = {"ready": "Ready", "in_review": "In review (merged, its evidence is missing)"}.get(
                    status or "", "Blocked (prerequisites not done)")
                self.reply(number, None, f"⏰ @{claim.owner} your claim expired at {fmt_time(deadline)}{simulated}: "
                                         f"no progress update since {since}. The issue is unassigned and back to **{back}**."
                                         f"{self.saved_note(number)}")
                continue
            if now >= deadline - dt.timedelta(hours=self.cfg.reminder_hours_before):
                marker = f"{REMINDER_MARK}{iso(deadline)} -->"
                if not any(marker in c["body"] for c in comments):
                    self.reply(number, None, f"{marker}\n⏳ @{claim.owner} this claim expires at **{fmt_time(deadline)}**{simulated}. "
                                             "Post a `/update` (Changed, Next, Blockers, Links) to keep it, or `/release` it.")
            self.set_status(issue, self.desired_status(issue, claim, self.unmet(self.prereqs(issue))))

    # ---- deployment gate ------------------------------------------------ #

    def deployed_ok(self, sha: str, environment: str) -> bool:
        """True when ``sha`` has a successful GitHub deployment to ``environment``."""
        deployments = self.gh.get(f"{self.gh.r}/deployments?sha={sha}&environment={urllib.parse.quote(environment)}&per_page=20")
        for d in deployments:
            statuses = self.gh.get(f"{self.gh.r}/deployments/{d['id']}/statuses?per_page=1")
            if statuses and statuses[0]["state"] == "success":
                return True
        return False

    def deploy_gate(self, environment: str, actor: str | None, ref: str | None, require_role: str | None,
                    sha: str | None = None, require_deployed: str | None = None) -> bool:
        ok = True
        out = [f"### Deployment gate: `{environment}`", ""]
        if require_deployed and sha:
            done = self.deployed_ok(sha, require_deployed)
            ok &= done
            out.append(f"- {'✅' if done else '⛔'} commit `{sha[:7]}` {'was' if done else 'was not'} deployed successfully to `{require_deployed}` first")
        if require_role and actor:
            role = self.gh.role(actor)
            allowed = role_at_least(role, require_role)
            ok &= allowed
            out.append(f"- {'✅' if allowed else '⛔'} @{actor} has role `{role}` (needs `{require_role}`)")
        if environment == "production" and ref is not None:
            tag = ref.startswith("refs/tags/v")
            ok &= tag
            out.append(f"- {'✅' if tag else '⛔'} ref `{ref}` {'is' if tag else 'is not'} a release tag (`v*`)")
        label = f"gate:deploy-{environment}"
        gates = [i for i in self.gh.paginate(f"{self.gh.r}/issues?state=all&labels={urllib.parse.quote(label)}") if "pull_request" not in i]
        for g in gates:
            p = self.prereq_status(g["number"])
            ok &= p.satisfied
            out.append(f"- {'✅' if p.satisfied else '⛔'} #{g['number']} {g['title']} — {p.reason}")
        if not gates:
            out.append(f"- ✅ no issues labelled `{label}`")
        out.append("")
        out.append("**Result:** " + ("allowed" if ok else "blocked"))
        text = "\n".join(out)
        print(text)
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a", encoding="utf-8") as fh:
                fh.write(text + "\n")
        return ok


# --------------------------------------------------------------------------- #
# Event dispatch
# --------------------------------------------------------------------------- #


def handle_event(bot: Bot, name: str, event: dict) -> None:
    action = event.get("action")
    actor = event.get("sender", {}).get("login", "")
    if actor in BOT_LOGINS:
        return
    if name == "issue_comment":
        if action != "created":
            return
        issue, comment = event["issue"], event["comment"]
        cmd = command_of(comment["body"])
        if not cmd:
            return
        verb, rest = cmd
        if "pull_request" in issue:
            if verb == "recheck":
                bot.gate_pr(issue["number"])
            return
        issue = bot.gh.issue(issue["number"])
        try:
            dispatch_command(bot, issue, verb, rest, actor, comment)
        except Exception:
            bot.gh.comment(issue["number"], f"⚠️ @{actor} `/{verb}` failed inside workbot; nothing was changed by this "
                           f"command. A maintainer can see the error in the [workflow run]({run_url()}).")
            raise
        return
    _handle_non_comment(bot, name, event, action, actor)


def run_url() -> str:
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    return f"{server}/{os.environ.get('GITHUB_REPOSITORY', '')}/actions/runs/{os.environ.get('GITHUB_RUN_ID', '')}"


def dispatch_command(bot: Bot, issue: dict, verb: str, rest: str, actor: str, comment: dict) -> None:
    if verb == "claim":
        bot.cmd_claim(issue, actor, rest, comment)
    elif verb == "update":
        bot.cmd_update(issue, actor, comment)
    elif verb == "start":
        bot.cmd_start(issue, actor, comment)
    elif verb == "release":
        bot.cmd_release(issue, actor, rest, comment)
    elif verb == "accept":
        bot.cmd_accept(issue, actor, comment)
    elif verb == "evidence":
        bot.gh.react(comment["id"], "eyes")
        if issue["state"] == "closed":
            bot.on_closed(issue)
    elif verb == "recheck":
        bot.refresh(issue["number"])
        bot.refresh_prs_for_issue(issue["number"])


def _handle_non_comment(bot: Bot, name: str, event: dict, action: str | None, actor: str) -> None:
    if name == "issues":
        issue = event["issue"]
        if action in ("opened", "edited", "milestoned", "demilestoned"):
            bot.refresh(issue["number"])
            if action == "edited":
                bot.refresh_dependents(issue["number"])
        elif action == "closed":
            bot.on_closed(bot.gh.issue(issue["number"]))
        elif action == "reopened":
            bot.on_reopened(bot.gh.issue(issue["number"]))
        elif action == "labeled" and is_work_item(issue):
            label = event["label"]["name"]
            if label in STATUS_BY_LABEL:
                bot.on_status_label(bot.gh.issue(issue["number"]), label, actor)
            elif label == WORK_LABEL:
                bot.refresh(issue["number"])
            elif label == bot.cfg.plan_label:
                bot.refresh_prs_for_issue(issue["number"])
        elif action == "unlabeled" and is_work_item(issue) and event["label"]["name"] == bot.cfg.plan_label:
            bot.refresh_prs_for_issue(issue["number"])
        elif action == "assigned" and is_work_item(issue):
            bot.on_assigned(issue, event["assignee"]["login"], actor)
        elif action == "unassigned" and is_work_item(issue):
            bot.on_unassigned(bot.gh.issue(issue["number"]), event["assignee"]["login"], actor)
        return
    if name in ("pull_request", "pull_request_target"):
        pr = event["pull_request"]
        if action == "closed":
            for n in bot.pr_linked_issues(pr["number"]):
                bot.refresh(n)
            return
        bot.gate_pr(pr["number"])


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def make_bot(args: argparse.Namespace) -> Bot:
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    repo = args.repo or os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        sys.exit("GITHUB_TOKEN and GITHUB_REPOSITORY (or --repo) are required")
    clock = parse_time(args.now) if getattr(args, "now", None) else None
    return Bot(GitHub(token, repo), Config.load(), clock=clock, dry_run=getattr(args, "dry_run", False))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--repo")
    sub = parser.add_subparsers(dest="cmd", required=True)
    ev = sub.add_parser("event", help="handle the GitHub Actions event in GITHUB_EVENT_PATH")
    ev.add_argument("--name", default=os.environ.get("GITHUB_EVENT_NAME"))
    ev.add_argument("--path", default=os.environ.get("GITHUB_EVENT_PATH"))
    sw = sub.add_parser("sweep", help="read missing evidence again; remind and expire claims; reconcile statuses")
    sw.add_argument("--now", help="simulated current time (ISO 8601), for verification only")
    sw.add_argument("--issue", type=int, help="limit to one issue (required with --now)")
    sw.add_argument("--dry-run", action="store_true")
    rf = sub.add_parser("refresh", help="recompute the status of issues")
    rf.add_argument("numbers", type=int, nargs="+")
    gp = sub.add_parser("gate-pr", help="evaluate the dependency gate of a pull request")
    gp.add_argument("number", type=int)
    dg = sub.add_parser("deploy-gate", help="check deployment prerequisites for an environment")
    dg.add_argument("--environment", required=True)
    dg.add_argument("--actor")
    dg.add_argument("--ref")
    dg.add_argument("--require-role")
    dg.add_argument("--sha")
    dg.add_argument("--require-deployed", help="environment the same commit must already be deployed to")
    args = parser.parse_args(argv)

    if args.cmd == "sweep" and args.now and not args.issue:
        parser.error("--now requires --issue, so a simulation never touches real claims")
    bot = make_bot(args)
    if args.cmd == "event":
        event = json.loads(Path(args.path).read_text(encoding="utf-8"))
        handle_event(bot, args.name, event)
    elif args.cmd == "sweep":
        bot.sweep(only=args.issue)
    elif args.cmd == "refresh":
        for n in args.numbers:
            print(f"#{n}: {bot.refresh(n)}")
    elif args.cmd == "gate-pr":
        return 0 if bot.gate_pr(args.number) else 1
    elif args.cmd == "deploy-gate":
        return 0 if bot.deploy_gate(args.environment, args.actor, args.ref, args.require_role,
                                    args.sha, args.require_deployed) else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
