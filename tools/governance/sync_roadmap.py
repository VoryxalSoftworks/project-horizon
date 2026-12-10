"""Sync .github/roadmap/backlog.toml to GitHub milestones and issues.

Creates what is missing and never rewrites an issue humans may have edited: existing
issues (found by their hidden `roadmap:<key>` marker) only get missing labels and their
milestone. Then every work item's status label is recomputed by workbot.

An item re-planned in the backlog (new scope or prerequisites) is pushed to its issue only
when named explicitly with --rewrite; check first that nobody has edited the issue body.

    py tools/governance/sync_roadmap.py [--dry-run] [--rewrite KEY ...]
"""

from __future__ import annotations

import argparse
import re
import time
import tomllib

from _common import ROOT, client, workbot

BACKLOG = ROOT / ".github" / "roadmap" / "backlog.toml"
MARK = "<!-- roadmap:{} -->"
BLOB = "https://github.com/VoryxalSoftworks/forecasting-saas-project/blob/main"
MARK_RE = re.compile(r"<!-- roadmap:([\w-]+) -->")
EVIDENCE_TEXT = {
    "merged-pr": "merged-pr — a merged PR that closes this issue, with all checks green",
    "workflow-run": "workflow-run — a successful run of a named workflow (e.g. infrastructure provisioning + smoke checks)",
    "acceptance": "acceptance — a maintainer verifies the outcome and comments /accept",
}


def work_body(item: dict, numbers: dict[str, int]) -> str:
    prereqs = "\n".join(f"- #{numbers[k]}" for k in item.get("prereqs", [])) or "_No response_"
    acceptance = "\n".join(f"- [ ] {a}" for a in item["acceptance"])
    evidence = item.get("evidence", "merged-pr")
    gates = item.get("gates", [])
    gate_note = ("\n\n> Deployment gate: must be done before deploying to " + ", ".join(f"`{g}`" for g in gates) + ".") if gates else ""
    return (
        f"### Outcome\n\n{item['outcome']}{gate_note}\n\n"
        f"### Acceptance criteria\n\n{acceptance}\n\n"
        f"### Prerequisites\n\n{prereqs}\n\n"
        f"### Completion evidence\n\n{EVIDENCE_TEXT[evidence]}\n\n"
        f"### Evidence details\n\n{item.get('evidence_details') or '_No response_'}\n\n"
        f"### Area\n\n{item['area']}\n\n"
        f"{MARK.format(item['key'])}\n"
    )


def milestone_description(m: dict) -> str:
    exit_ = " ".join(f"({i}) {e}" for i, e in enumerate(m["exit"], 1))
    return f"Owner: @{m['owner']} ({m['owner_team']}). Goal: {m['goal']} Exit criteria: {exit_}"[:1000]


def tracking_body(m: dict, items: list[dict], numbers: dict[str, int]) -> str:
    def link_keys(text: str) -> str:
        return re.sub(r"\b(p\d-[\w-]+)\b", lambda k: f"#{numbers[k.group(1)]}" if k.group(1) in numbers else k.group(1), text)

    exit_lines = "\n".join(f"- [ ] {link_keys(e)}" for e in m["exit"])
    work = "\n".join(f"- #{numbers[i['key']]}" for i in items)
    return (
        f"**Owner:** @{m['owner']} (accountable) · **Team:** @VoryxalSoftworks/{m['owner_team']}\n"
        f"**Due:** {m['due']}\n\n"
        f"### Goal\n\n{m['goal']}\n\n"
        f"### Exit criteria\n\nEach criterion is verified by the linked work item's completion evidence; "
        f"the milestone closes when all of them are closed with `evidence:verified`.\n\n{exit_lines}\n\n"
        f"### Work items\n\n{work}\n\n"
        f"Source: [`.github/roadmap/backlog.toml`]({BLOB}/.github/roadmap/backlog.toml) · "
        f"[roadmap]({BLOB}/docs/00-product/roadmap.md)\n\n"
        f"{MARK.format('milestone-' + m['key'])}\n"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-refresh", action="store_true")
    parser.add_argument("--rewrite", action="append", default=[], metavar="KEY",
                        help="regenerate title and body of this existing item from the backlog (repeatable)")
    args = parser.parse_args()
    gh = client(args.repo)
    data = tomllib.loads(BACKLOG.read_text(encoding="utf-8"))
    milestones, items = data["milestone"], data["issue"]

    # Validate before touching anything.
    keys: set[str] = set()
    for it in items:
        for p in it.get("prereqs", []):
            if p not in keys:
                raise SystemExit(f"{it['key']}: prerequisite {p} is not defined earlier in the backlog")
        keys.add(it["key"])
    unknown = set(args.rewrite) - keys
    if unknown:
        raise SystemExit(f"--rewrite: unknown backlog keys {sorted(unknown)}")

    # Milestones
    existing_ms = {m["title"]: m for m in gh.paginate(f"{gh.r}/milestones?state=all")}
    ms_number: dict[str, int] = {}
    for m in milestones:
        body = {"title": m["title"], "description": milestone_description(m), "due_on": f"{m['due']}T23:59:59Z"}
        if m["title"] in existing_ms:
            ms_number[m["key"]] = existing_ms[m["title"]]["number"]
            if not args.dry_run:
                gh.patch(f"{gh.r}/milestones/{ms_number[m['key']]}", body)
            print(f"milestone {m['title']}: updated")
        elif args.dry_run:
            print(f"milestone {m['title']}: would create")
        else:
            ms_number[m["key"]] = gh.post(f"{gh.r}/milestones", body)["number"]
            print(f"milestone {m['title']}: created")

    # Existing roadmap issues, by marker
    numbers: dict[str, int] = {}
    existing: dict[str, dict] = {}
    for issue in gh.paginate(f"{gh.r}/issues?state=all"):
        m = MARK_RE.search(issue.get("body") or "")
        if m and "pull_request" not in issue:
            existing[m.group(1)] = issue
            numbers[m.group(1)] = issue["number"]

    created = 0
    for it in items:
        labels = [workbot.WORK_LABEL, f"area:{it['area']}"] + [f"gate:deploy-{g}" for g in it.get("gates", [])]
        if it["key"] in existing:
            issue = existing[it["key"]]
            have = {l["name"] for l in issue["labels"]}
            missing = [l for l in labels if l not in have]
            if missing and not args.dry_run:
                gh.post(f"{gh.r}/issues/{issue['number']}/labels", {"labels": missing})
            if not issue.get("milestone") and not args.dry_run:
                gh.patch(f"{gh.r}/issues/{issue['number']}", {"milestone": ms_number[it["milestone"]]})
            rewritten = it["key"] in args.rewrite
            if rewritten and not args.dry_run:
                # Prerequisites are defined earlier in the backlog, so their numbers are known here.
                gh.patch(f"{gh.r}/issues/{issue['number']}", {"title": it["title"], "body": work_body(it, numbers)})
            print(f"#{issue['number']} {it['key']}: exists" + (f", added {missing}" if missing else "")
                  + (", rewritten from backlog" if rewritten else ""))
            continue
        if args.dry_run:
            numbers[it["key"]] = -1
            print(f"{it['key']}: would create")
            continue
        payload = {"title": it["title"], "body": work_body(it, numbers), "labels": labels,
                   "milestone": ms_number[it["milestone"]], "type": "Task"}
        try:
            issue = gh.post(f"{gh.r}/issues", payload)
        except workbot.GitHubError as exc:  # issue types unavailable: create without
            if "type" not in str(exc).lower():
                raise
            payload.pop("type")
            issue = gh.post(f"{gh.r}/issues", payload)
        numbers[it["key"]] = issue["number"]
        created += 1
        print(f"#{issue['number']} {it['key']}: created")
        time.sleep(1)  # stay under the secondary rate limit for content creation

    # Milestone tracking issues
    for m in milestones:
        key = f"milestone-{m['key']}"
        mine = [i for i in items if i["milestone"] == m["key"]]
        if key in existing or args.dry_run:
            print(f"{key}: {'exists' if key in existing else 'would create'}")
            if key in existing and not args.dry_run:
                gh.patch(f"{gh.r}/issues/{existing[key]['number']}", {"body": tracking_body(m, mine, numbers)})
            continue
        issue = gh.post(f"{gh.r}/issues", {
            "title": f"Milestone: {m['title']}", "body": tracking_body(m, mine, numbers),
            "labels": ["kind:milestone"], "milestone": ms_number[m["key"]], "assignees": [m["owner"]]})
        print(f"#{issue['number']} {key}: created")
        time.sleep(1)

    print(f"\n{created} work items created")
    if args.dry_run or args.no_refresh:
        return 0

    bot = workbot.Bot(gh, workbot.Config.load())
    for it in items:
        print(f"#{numbers[it['key']]} {it['key']}: {bot.refresh(numbers[it['key']])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
