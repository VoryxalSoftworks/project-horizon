"""Contributor leaderboard: credit for finished, verified work (docs/03-engineering/work-management.md §10).

Called by roadmap_progress.py, so one run fills one data file (`contributors` in roadmap-progress.json),
the dashboard and docs/status/leaderboard.md.

Score: every `kind:work` issue closed as completed with `evidence:verified`, roadmap item or not,
credited to its owner and weighted by its tier (Tier 1 = 1, Tier 2 = 2, Tier 3 = 3).
    owner   the `owner` on workbot's latest claim card on the issue; without one, the author of the
            merged pull request that closes it
    tier    as the `horizon/approval` check computes it: max(change_tier(files of the merged closing
            PR), 3 if the issue's area is a Tier 3 area else 1). No merged PR: the area rule alone.
Shown beside the score, never counted in it: merged PRs authored, and PRs reviewed (one per PR, own
PRs and pending reviews excluded). Two windows: all time, and the last 30 days (by issue closed time,
PR merge time and review time). Bots are left out. People appear by GitHub login only.
"""

from __future__ import annotations

import datetime as dt
import json
import pathlib
import sys
from collections.abc import Iterable
from typing import Any

from _common import workbot

FILE = "leaderboard.md"
WINDOW_DAYS = 30
WINDOWS = (("all_time", "All time"), ("last_30_days", f"Last {WINDOW_DAYS} days"))
BOTS = frozenset(workbot.BOT_LOGINS | {"dependabot", "renovate", "workbot", "github-actions"})
COUNTED_REVIEWS = frozenset({"APPROVED", "CHANGES_REQUESTED", "COMMENTED"})

ISSUE_QUERY = """query($o:String!,$n:String!,$i:Int!){repository(owner:$o,name:$n){issue(number:$i){
  comments(last:100){pageInfo{hasPreviousPage} nodes{author{login} body}}
  closedByPullRequestsReferences(first:20,includeClosedPrs:true){pageInfo{hasNextPage} nodes{
    number merged author{login}
    files(first:100){pageInfo{hasNextPage} nodes{path}}}}}}}"""
PRS_QUERY = """query($o:String!,$n:String!,$after:String){repository(owner:$o,name:$n){
  pullRequests(states:MERGED,first:50,after:$after,orderBy:{field:CREATED_AT,direction:ASC}){
    pageInfo{hasNextPage endCursor}
    nodes{number author{login} mergedAt reviews(first:100){pageInfo{hasNextPage} nodes{author{login} submittedAt state}}}}}}"""


def _warn_if_full(connection: dict, flag: str, what: str) -> None:
    """Queries take one page; say so when a connection holds more, so a short count is never silent."""
    if connection.get("pageInfo", {}).get(flag):
        print(f"WARNING: {what} has more than one page; only the first was read", file=sys.stderr)


def is_bot(login: str | None) -> bool:
    return not login or login.endswith("[bot]") or login in BOTS


def _login(node: dict | None) -> str:
    return (node or {}).get("login") or ""


def _labels(issue: dict) -> set[str]:
    return {lb["name"] for lb in issue.get("labels", [])}


def _area(issue: dict) -> str:
    return next((lb.split(":", 1)[1] for lb in _labels(issue) if lb.startswith("area:")), "")


def counted(issue: dict) -> bool:
    """Closed as completed with verified evidence."""
    return (
        issue["state"] == "closed"
        and issue.get("state_reason") != "not_planned"
        and workbot.VERIFIED_LABEL in _labels(issue)
        and "pull_request" not in issue
    )


# --------------------------------------------------------------------------- collecting (GitHub)


def collect(gh: Any, issues: Iterable[dict]) -> tuple[dict[int, dict], list[dict]]:
    """Per counted issue: its comments and closing PRs; plus every merged PR with its reviews."""
    details: dict[int, dict] = {}
    for issue in issues:
        if not counted(issue):
            continue
        node = gh.graphql(ISSUE_QUERY, o=gh.owner, n=gh.name, i=issue["number"])["repository"]["issue"]
        _warn_if_full(node["comments"], "hasPreviousPage", f"#{issue['number']} comments (the claim card may be older)")
        _warn_if_full(node["closedByPullRequestsReferences"], "hasNextPage", f"#{issue['number']} closing PRs")
        prs = []
        for p in node["closedByPullRequestsReferences"]["nodes"]:
            paths = [f["path"] for f in p["files"]["nodes"]]
            if p["files"]["pageInfo"]["hasNextPage"]:  # more than 100 files: list them all over REST
                paths = [f["filename"] for f in gh.paginate(f"{gh.r}/pulls/{p['number']}/files")]
            prs.append({"number": p["number"], "merged": p["merged"], "author": _login(p["author"]), "paths": paths})
        comments = [{"author": _login(c["author"]), "body": c["body"]} for c in node["comments"]["nodes"]]
        details[issue["number"]] = {"comments": comments, "prs": prs}
    merged: list[dict] = []
    after = None
    while True:
        page = gh.graphql(PRS_QUERY, o=gh.owner, n=gh.name, after=after)["repository"]["pullRequests"]
        for p in page["nodes"]:
            _warn_if_full(p["reviews"], "hasNextPage", f"PR #{p['number']} reviews")
            reviews = [
                {"author": _login(r["author"]), "submitted_at": r["submittedAt"], "state": r["state"]}
                for r in p["reviews"]["nodes"]
            ]
            merged.append({"number": p["number"], "author": _login(p["author"]), "merged_at": p["mergedAt"],
                           "reviews": reviews})
        if not page["pageInfo"]["hasNextPage"]:
            return details, merged
        after = page["pageInfo"]["endCursor"]


def load_contributions(path: pathlib.Path) -> dict[str, Any]:
    """Offline input: {"details": {number: ...}, "prs": [...]} as collect() gives, "activity" as activity.collect()."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    return {"details": {int(k): v for k, v in raw.get("details", {}).items()}, "prs": raw.get("prs", []),
            "activity": raw.get("activity", {"prs": [], "main": []})}


# --------------------------------------------------------------------------- scoring (pure)


def owner_of(detail: dict) -> str | None:
    """The owner on workbot's latest claim card; else the merged closing PR's author; else None."""
    for c in reversed(detail.get("comments", [])):
        if c["author"] in workbot.BOT_LOGINS and c["body"].startswith(workbot.CARD_MARK):
            meta = c["body"][len(workbot.CARD_MARK):].split(" -->", 1)[0]
            try:
                owner = json.loads(meta).get("owner")
            except json.JSONDecodeError:
                continue
            if owner:
                return str(owner)
    return next((p["author"] for p in detail.get("prs", []) if p["merged"] and p["author"]), None)


def tier_of(detail: dict, area: str, cfg: workbot.Config) -> int:
    paths = {path for p in detail.get("prs", []) if p["merged"] for path in p["paths"]}
    change = workbot.change_tier(paths, cfg)[0] if paths else 1
    return max(change, 3 if area in cfg.tier3_areas else 1)


def verified_items(issues: Iterable[dict], details: dict[int, dict], cfg: workbot.Config) -> list[dict]:
    """One record per counted issue that has a person as owner."""
    out = []
    for issue in issues:
        if not counted(issue):
            continue
        detail = details.get(issue["number"], {})
        owner = owner_of(detail)
        if owner is None:
            print(f"WARNING: #{issue['number']} is verified but has no owner; not credited", file=sys.stderr)
            continue
        if is_bot(owner):
            continue
        out.append({"number": issue["number"], "owner": owner, "tier": tier_of(detail, _area(issue), cfg),
                    "closed_at": issue.get("closed_at")})
    return out


def _since(as_of: str, days: int) -> dt.datetime:
    return workbot.parse_time(as_of) - dt.timedelta(days=days)


def _within(ts: str | None, since: dt.datetime | None) -> bool:
    return since is None or (ts is not None and workbot.parse_time(ts) >= since)


def _rank(items: list[dict], prs: list[dict], since: dt.datetime | None) -> list[dict]:
    people: dict[str, dict] = {}

    def row(login: str) -> dict:
        return people.setdefault(login, {"login": login, "score": 0, "items": 0, "by_tier": [0, 0, 0],
                                         "merged_prs": 0, "reviews": 0})

    for it in items:
        if _within(it["closed_at"], since):
            r = row(it["owner"])
            r["score"] += it["tier"]
            r["items"] += 1
            r["by_tier"][it["tier"] - 1] += 1
    for pr in prs:
        if not is_bot(pr["author"]) and _within(pr["merged_at"], since):
            row(pr["author"])["merged_prs"] += 1
        reviewers = {
            rv["author"]
            for rv in pr["reviews"]
            if rv["state"] in COUNTED_REVIEWS
            and rv["author"] != pr["author"]
            and not is_bot(rv["author"])
            and _within(rv["submitted_at"], since)
        }
        for login in reviewers:
            row(login)["reviews"] += 1
    return sorted(people.values(), key=lambda r: (-r["score"], -r["items"], -r["merged_prs"], -r["reviews"], r["login"]))


def contributors(
    issues: list[dict], details: dict[int, dict], prs: list[dict], cfg: workbot.Config, *, as_of: str,
    items: list[dict] | None = None,
) -> dict[str, Any]:
    """The board. Pass `items` when verified_items() already ran, so that it doesn't warn twice."""
    if items is None:
        items = verified_items(issues, details, cfg)
    return {
        "window_days": WINDOW_DAYS,
        "all_time": _rank(items, prs, None),
        "last_30_days": _rank(items, prs, _since(as_of, WINDOW_DAYS)),
    }


# --------------------------------------------------------------------------- view


def render_markdown(data: dict) -> str:
    board = data["contributors"]
    lines = [
        "# Contributor Leaderboard",
        "",
        "| | |",
        "|---|---|",
        "| **Status** | Generated: do not edit by hand |",
        f"| **Last reviewed** | {data['as_of'][:10]} |",
        "| **Related** | [Dashboard](index.html) · [Roadmap progress](roadmap-progress.md) · "
        "[Data](roadmap-progress.json) · "
        "[Work management §10](../03-engineering/work-management.md#10-roadmap-progress) |",
        "",
        f"Generated by `tools/governance/roadmap_progress.py`, as of {data['as_of']}. **Score** is the work items a "
        "person owned that closed with `evidence:verified`, each weighted by its tier (Tier 1 = 1, Tier 2 = 2, "
        "Tier 3 = 3). Merged PRs and PRs reviewed are shown for context and don't count toward the score. "
        "Bots are left out.",
    ]
    for key, title in WINDOWS:
        lines += ["", f"## {title}", ""]
        if not board[key]:
            lines.append("No verified work items yet.")
            continue
        lines += [
            "| Rank | Contributor | Score | Work items | Tier 1 / 2 / 3 | Merged PRs | PRs reviewed |",
            "|---:|---|---:|---:|---:|---:|---:|",
        ]
        lines += [
            f"| {n} | [@{r['login']}](https://github.com/{r['login']}) | {r['score']} | {r['items']} | "
            f"{' / '.join(map(str, r['by_tier']))} | {r['merged_prs']} | {r['reviews']} |"
            for n, r in enumerate(board[key], 1)
        ]
    return "\n".join(lines) + "\n"
