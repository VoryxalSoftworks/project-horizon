"""Roadmap progress: how much of each phase and milestone is done.

Sources:
    .github/roadmap/roadmap.toml, backlog/phase-*.toml   phases, milestones, work items (sync_roadmap.load)
    GitHub                                               every `kind:work` issue, matched to its backlog
                                                         key by the hidden `roadmap:<key>` marker

Writes, in docs/status/:
    roadmap-progress.json   the data; the two views below are rendered from it alone
    roadmap-progress.md     the report
    index.html              the dashboard; the same JSON is inlined between its data markers
    leaderboard.md          the contributor leaderboard, from the data's `contributors` (leaderboard.py)

The data's `activity`, which only the dashboard shows, is the contribution calendar (activity.py).

Counting (docs/03-engineering/work-management.md §10): each backlog item falls in one bucket.
    done          closed with `evidence:verified`
    in_review     `status:in-review`, or closed without `evidence:verified` (workbot reopens those)
    in_progress   `status:in-progress` or `status:claimed`
    ready         `status:ready`
    blocked       `status:blocked`
    untracked     no issue yet, or an open issue with no status label
    not_planned   closed as not planned: listed, but left out of every total
% complete = done / total.

The files are rewritten only when something besides `as_of` changed, so a second run on the same day with
no news changes nothing. The calendar's window moves every day. Read-only on GitHub.

    py tools/governance/roadmap_progress.py [--repo OWNER/NAME] [--issues FILE [--contributions FILE]]
                                            [--roadmap DIR] [--out DIR] [--as-of TIME]
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import pathlib
import re
import sys
from collections.abc import Iterable, Sequence
from typing import Any

import activity
import leaderboard
from _common import DEFAULT_REPO, ROOT, client, workbot
from sync_roadmap import MARK_RE, ROADMAP_DIR, load, validate

OUT_DIR = ROOT / "docs" / "status"
DATA_FILE = "roadmap-progress.json"
REPORT_FILE = "roadmap-progress.md"
PAGE_FILE = "index.html"
SCHEMA = 3  # 2: adds `contributors` (the leaderboard); 3: adds `activity` (the contribution calendar)

BUCKETS = ("done", "in_review", "in_progress", "ready", "blocked", "untracked")
NOT_PLANNED = "not_planned"
HEADERS = {
    "done": "Done",
    "in_review": "In review",
    "in_progress": "In progress",
    "ready": "Ready",
    "blocked": "Blocked",
}
# Open issues: the first status label found, in this order, decides the bucket.
STATUS_BUCKETS = (
    (workbot.STATUS["in_review"], "in_review"),
    (workbot.STATUS["in_progress"], "in_progress"),
    (workbot.STATUS["claimed"], "in_progress"),
    (workbot.STATUS["ready"], "ready"),
    (workbot.STATUS["blocked"], "blocked"),
)
DATA_RE = re.compile(r'(<script type="application/json" id="roadmap-data">)(.*?)(</script>)', re.S)


# --------------------------------------------------------------------------- collecting


def collect(gh: Any) -> list[dict]:
    """Every work item issue, open or closed, in one paginated listing."""
    return list(gh.paginate(f"{gh.r}/issues?state=all&labels={workbot.WORK_LABEL}"))


def index_issues(issues: Iterable[dict]) -> dict[str, dict]:
    """Backlog key -> issue, by the `roadmap:<key>` marker. Pull requests are skipped.

    Two issues with the same marker (a closed duplicate and its replacement, say): the open one wins,
    then the newest, and a warning names both.
    """
    by_key: dict[str, dict] = {}
    for issue in issues:
        found = MARK_RE.search(issue.get("body") or "")
        if not found or "pull_request" in issue:
            continue
        key = found.group(1)
        if key in by_key:
            kept, other = sorted((issue, by_key[key]), key=lambda i: (i["state"] == "open", i["number"]), reverse=True)
            print(
                f"WARNING: {key} is on #{kept['number']} and #{other['number']}; counting #{kept['number']}",
                file=sys.stderr,
            )
            issue = kept
        by_key[key] = issue
    return by_key


# --------------------------------------------------------------------------- counting


def bucket_of(issue: dict | None) -> str:
    if issue is None:
        return "untracked"
    labels = {lb["name"] for lb in issue.get("labels", [])}
    if issue["state"] == "closed":
        if issue.get("state_reason") == "not_planned":
            return NOT_PLANNED
        return "done" if workbot.VERIFIED_LABEL in labels else "in_review"
    return next((bucket for label, bucket in STATUS_BUCKETS if label in labels), "untracked")


def count(buckets: Iterable[str]) -> dict[str, Any]:
    counts: dict[str, Any] = dict.fromkeys(BUCKETS, 0)
    for b in buckets:
        if b != NOT_PLANNED:
            counts[b] += 1
    counts["total"] = sum(counts[b] for b in BUCKETS)
    counts["percent"] = round(100 * counts["done"] / counts["total"], 1) if counts["total"] else 0.0
    return counts


def build(
    phases: list[dict],
    milestones: list[dict],
    items: list[dict],
    issues_by_key: dict[str, dict],
    *,
    repository: str,
    as_of: str,
) -> dict[str, Any]:
    phase_of = {m["key"]: m["phase"] for m in milestones}
    rows = []
    for it in items:
        issue = issues_by_key.get(it["key"])
        rows.append(
            {
                "key": it["key"],
                "number": issue["number"] if issue else None,
                "title": it["title"],
                "phase": phase_of[it["milestone"]],
                "milestone": it["milestone"],
                "area": it["area"],
                "bucket": bucket_of(issue),
            }
        )
    out_phases = []
    for p in phases:
        ms = [m for m in milestones if m["phase"] == p["key"]]
        out_phases.append(
            {
                "key": p["key"],
                "title": p["title"],
                "counts": count(r["bucket"] for r in rows if r["phase"] == p["key"]),
                "milestones": [
                    {
                        "key": m["key"],
                        "title": m["title"],
                        "due": m["due"],
                        "counts": count(r["bucket"] for r in rows if r["milestone"] == m["key"]),
                    }
                    for m in ms
                ],
            }
        )
    return {
        "schema": SCHEMA,
        "as_of": as_of,
        "repository": repository,
        "totals": count(r["bucket"] for r in rows),
        "phases": out_phases,
        "items": rows,
        "not_planned": [{"key": r["key"], "number": r["number"]} for r in rows if r["bucket"] == NOT_PLANNED],
    }


# --------------------------------------------------------------------------- views


def _issue_link(repository: str, number: int | None) -> str:
    return f"[#{number}](https://github.com/{repository}/issues/{number})" if number else "no issue yet"


def _row(name: str, c: dict) -> str:
    cells = " | ".join(str(c[b]) for b in HEADERS)
    return f"| {name} | {cells} | {c['total']} | {c['percent']:.1f} % |"


def render_markdown(data: dict) -> str:
    repo, totals = data["repository"], data["totals"]
    header = "| {} | " + " | ".join(HEADERS.values()) + " | Total | % complete |"
    rule = "|---|" + "---:|" * (len(HEADERS) + 2)
    lines = [
        "# Roadmap Progress",
        "",
        "| | |",
        "|---|---|",
        "| **Status** | Generated: do not edit by hand |",
        f"| **Last reviewed** | {data['as_of'][:10]} |",
        "| **Related** | [Dashboard](index.html) · [Data](roadmap-progress.json) · "
        "[Roadmap](../00-product/roadmap.md) · "
        "[Work management §10](../03-engineering/work-management.md#10-roadmap-progress) |",
        "",
        f"Generated by `tools/governance/roadmap_progress.py` from `{DATA_FILE}`, as of {data['as_of']}. "
        "A work item is done when it is closed with `evidence:verified`; items closed as not planned are not counted.",
        "",
        f"**Overall: {totals['percent']:.1f} % complete** ({totals['done']} of {totals['total']} work items done).",
        "",
        header.format("Phase"),
        rule,
        *(_row(p["title"], p["counts"]) for p in data["phases"]),
        _row("**All phases**", totals),
    ]
    for p in data["phases"]:
        lines += ["", f"## {p['title']}", "", header.format("Milestone"), rule]
        lines += [_row(m["title"], m["counts"]) for m in p["milestones"]]
    untracked = [it for it in data["items"] if it["bucket"] == "untracked"]
    if untracked:
        lines += [
            "",
            "## Untracked",
            "",
            "Counted in the totals but in no status column: no issue yet, or an open issue with no status label.",
            "",
        ]
        lines += [f"- `{it['key']}` {it['title']}: {_issue_link(repo, it['number'])}" for it in untracked]
    if data["not_planned"]:
        lines += ["", "## Not planned", "", "Closed as not planned, so left out of every total.", ""]
        lines += [f"- `{it['key']}`: {_issue_link(repo, it['number'])}" for it in data["not_planned"]]
    return "\n".join(lines) + "\n"


def _json(data: dict) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def embed(page: str, data: dict) -> str:
    """Put the data into the page between its JSON markers. `<` is escaped so no value can end the script."""
    if not DATA_RE.search(page):
        raise SystemExit(f"{PAGE_FILE}: the roadmap-data script element is missing")
    payload = "\n" + _json(data).replace("<", "\\u003c")
    return DATA_RE.sub(lambda m: m.group(1) + payload + m.group(3), page, count=1)


def write(out: pathlib.Path, data: dict) -> dict:
    """Write the data file and both views. Keep the previous data when only `as_of` would change."""
    path = out / DATA_FILE
    if path.exists():
        old = json.loads(path.read_text(encoding="utf-8"))
        if {**old, "as_of": None} == {**data, "as_of": None}:
            data = old
    path.write_text(_json(data), encoding="utf-8", newline="\n")
    (out / REPORT_FILE).write_text(render_markdown(data), encoding="utf-8", newline="\n")
    (out / leaderboard.FILE).write_text(leaderboard.render_markdown(data), encoding="utf-8", newline="\n")
    page = out / PAGE_FILE
    page.write_text(embed(page.read_text(encoding="utf-8"), data), encoding="utf-8", newline="\n")
    return data


# --------------------------------------------------------------------------- entry point


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", help=f"OWNER/NAME (default: $GITHUB_REPOSITORY or {DEFAULT_REPO})")
    parser.add_argument("--issues", type=pathlib.Path, help="read issues from this JSON file instead of GitHub")
    parser.add_argument(
        "--contributions", type=pathlib.Path, help="with --issues: leaderboard and calendar input as JSON"
    )
    parser.add_argument("--roadmap", type=pathlib.Path, default=ROADMAP_DIR, help="roadmap directory")
    parser.add_argument("--out", type=pathlib.Path, default=OUT_DIR, help="output directory")
    parser.add_argument("--as-of", help="timestamp to record (default: now, UTC)")
    args = parser.parse_args(argv)

    as_of = args.as_of or dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    phases, milestones, items = load(args.roadmap)
    validate(phases, milestones, items)
    if args.issues:
        issues = json.loads(args.issues.read_text(encoding="utf-8"))
        repository = args.repo or DEFAULT_REPO
        if args.contributions:
            extra = leaderboard.load_contributions(args.contributions)
        else:
            print("WARNING: --issues without --contributions: the leaderboard and the calendar will be empty", file=sys.stderr)
            extra = {"details": {}, "prs": [], "activity": {"prs": [], "main": []}}
        details, prs, recent = extra["details"], extra["prs"], extra["activity"]
    else:
        gh = client(args.repo)
        issues, repository = collect(gh), gh.repo
        details, prs = leaderboard.collect(gh, issues)
        recent = activity.collect(gh, as_of=as_of)
    data = build(phases, milestones, items, index_issues(issues), repository=repository, as_of=as_of)
    cfg = workbot.Config.load()
    verified = leaderboard.verified_items(issues, details, cfg)
    data["contributors"] = leaderboard.contributors(issues, details, prs, cfg, as_of=as_of, items=verified)
    data["activity"] = activity.calendar(recent, verified, as_of=as_of)
    data = write(args.out, data)
    t = data["totals"]
    print(f"roadmap progress as of {data['as_of']}: {t['percent']:.1f} % ({t['done']} of {t['total']} done)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
