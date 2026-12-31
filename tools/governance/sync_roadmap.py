"""Sync the roadmap to GitHub: milestones, work items and phase tracking issues.

Sources (docs/03-engineering/work-management.md §2):
    .github/roadmap/roadmap.toml        phases and milestones
    .github/roadmap/backlog/phase-*.toml work items, read in file-name order
    .github/roadmap/backlog/items/*.toml work items added since, a file for each, named after its key

What it does, idempotently:
  - creates or updates one GitHub milestone per roadmap milestone (title, description, due date);
  - creates missing work items; on existing ones (found by their hidden `roadmap:<key>`
    marker) it adds missing labels, removes `gate:` and `area:` labels the backlog no longer declares,
    and moves the issue to its backlog milestone;
  - creates or updates one tracking issue per phase (label kind:milestone);
  - recomputes every work item's status through workbot.

It never rewrites the title or body of an existing issue unless asked: --rewrite KEY for one
item, or --rewrite all for every item whose generated title or body differs. `all` skips items
someone has claimed (claimed, in progress, in review) unless they are also named explicitly.

    py tools/governance/sync_roadmap.py [--dry-run] [--rewrite KEY|all ...] [--close-stale-milestones]
"""

from __future__ import annotations

import argparse
import pathlib
import re
import time
import tomllib
import urllib.parse

from _common import DEFAULT_REPO, ROOT, client, workbot

ROADMAP_DIR = ROOT / ".github" / "roadmap"
MARK = "<!-- roadmap:{} -->"
REPO_URL = f"https://github.com/{DEFAULT_REPO}"
BLOB = f"{REPO_URL}/blob/main"
MARK_RE = re.compile(r"<!-- roadmap:([\w-]+) -->")
KEY_RE = re.compile(r"\b(p\d-[\w-]+)\b")
ACTIVE = {"status:claimed", "status:in-progress", "status:in-review"}
EVIDENCE_TEXT = {
    "merged-pr": "merged-pr — a merged PR that closes this issue, with all checks green",
    "workflow-run": "workflow-run — a successful run of a named workflow (e.g. infrastructure provisioning + smoke checks)",
    "acceptance": "acceptance — a maintainer verifies the outcome and comments /accept",
}


# --------------------------------------------------------------------------- loading


def load(roadmap_dir: pathlib.Path = ROADMAP_DIR) -> tuple[list[dict], list[dict], list[dict]]:
    roadmap = tomllib.loads((roadmap_dir / "roadmap.toml").read_text(encoding="utf-8"))
    items: list[dict] = []
    for path in sorted((roadmap_dir / "backlog").glob("phase-*.toml")):
        items += tomllib.loads(path.read_text(encoding="utf-8")).get("issue", [])
    for path in sorted((roadmap_dir / "backlog" / "items").glob("*.toml")):
        item = tomllib.loads(path.read_text(encoding="utf-8"))
        if item.get("key") != path.stem:
            raise SystemExit(f"{path.name}: its key is {item.get('key')!r}, and the file is named after the key")
        items.append(item)
    return roadmap["phase"], roadmap["milestone"], prerequisites_first(items)


def prerequisites_first(items: list[dict]) -> list[dict]:
    """In the order they came, but each behind its prerequisites, which can be in any file. One that is unknown, or that
    waits for itself, changes nothing here: `validate` names it."""
    by_key = {item["key"]: item for item in items}
    done: set[int] = set()
    found: list[dict] = []

    def add(item: dict) -> None:
        if id(item) in done:
            return
        done.add(id(item))
        for key in item.get("prereqs", []):
            if key in by_key:
                add(by_key[key])
        found.append(item)

    for item in items:
        add(item)
    return found


def validate(phases: list[dict], milestones: list[dict], items: list[dict]) -> None:
    errors: list[str] = []
    phase_keys = {p["key"] for p in phases}
    ms_keys = set()
    for m in milestones:
        if m["phase"] not in phase_keys:
            errors.append(f"milestone {m['key']}: unknown phase {m['phase']}")
        if m["key"] in ms_keys:
            errors.append(f"milestone {m['key']}: duplicate key")
        ms_keys.add(m["key"])
    seen: set[str] = set()
    for it in items:
        if it["key"] in seen:
            errors.append(f"{it['key']}: duplicate key")
        if it["milestone"] not in ms_keys:
            errors.append(f"{it['key']}: unknown milestone {it['milestone']}")
        for p in it.get("prereqs", []):
            if p not in seen:
                errors.append(f"{it['key']}: prerequisite {p} is not defined earlier in the backlog")
        seen.add(it["key"])
    for m in milestones:
        for e in m["exit"]:
            for k in KEY_RE.findall(e):
                if k not in seen:
                    errors.append(f"milestone {m['key']}: exit criterion names unknown item {k}")
    if errors:
        raise SystemExit("roadmap is invalid:\n  " + "\n  ".join(errors))


# --------------------------------------------------------------------------- rendering


def work_body(item: dict, numbers: dict[str, int]) -> str:
    prereqs = "\n".join(f"- #{numbers[k]}" for k in item.get("prereqs", [])) or "_No response_"
    acceptance = "\n".join(f"- [ ] {a}" for a in item["acceptance"])
    evidence = item.get("evidence", "merged-pr")
    gates = item.get("gates", [])
    gate_note = (
        ("\n\n> Deployment gate: must be done before deploying to " + ", ".join(f"`{g}`" for g in gates) + ".")
        if gates
        else ""
    )
    return (
        f"### Outcome\n\n{item['outcome']}{gate_note}\n\n"
        f"### Acceptance criteria\n\n{acceptance}\n\n"
        f"### Prerequisites\n\n{prereqs}\n\n"
        f"### Completion evidence\n\n{EVIDENCE_TEXT[evidence]}\n\n"
        f"### Evidence details\n\n{item.get('evidence_details') or '_No response_'}\n\n"
        f"### Area\n\n{item['area']}\n\n"
        f"{MARK.format(item['key'])}\n"
    )


def link_keys(text: str, numbers: dict[str, int]) -> str:
    return KEY_RE.sub(lambda k: f"#{numbers[k.group(1)]}" if numbers.get(k.group(1), -1) > 0 else k.group(1), text)


def milestone_description(m: dict, phase: dict) -> str:
    exit_ = " ".join(f"({i}) {KEY_RE.sub('', e).replace(' ()', '').strip()}" for i, e in enumerate(m["exit"], 1))
    return (f"{phase['title']}. Owner: @{m['owner']} ({m['owner_team']}). Goal: {m['goal']} Exit criteria: {exit_}")[
        :1000
    ]


def tracking_body(
    phase: dict, milestones: list[dict], items: list[dict], numbers: dict[str, int], ms_number: dict[str, int]
) -> str:
    sections = []
    for m in milestones:
        mine = [i for i in items if i["milestone"] == m["key"]]
        exit_lines = "\n".join(f"- [ ] {link_keys(e, numbers)}" for e in m["exit"])
        link = (
            f"[{m['title']}]({REPO_URL}/milestone/{ms_number[m['key']]})"
            if ms_number.get(m["key"], -1) > 0
            else m["title"]
        )
        sections.append(
            f"### {link}\n\n"
            f"**Due:** {m['due']} · **Owner:** @{m['owner']} · **Team:** @VoryxalSoftworks/{m['owner_team']} · "
            f"**Work items:** {len(mine)}\n\n{m['goal']}\n\n{exit_lines}"
        )
    due = max(m["due"] for m in milestones)
    return (
        f"**Owner:** @{phase['owner']} (accountable) · **Team:** @VoryxalSoftworks/{phase['owner_team']}\n"
        f"**Due:** {due}\n\n"
        f"### Goal\n\n{phase['goal']}\n\n"
        f"Milestones climb the environment ladder: local → sandbox → AWS → production. Each exit criterion "
        f"is proved by the linked work item's completion evidence; a milestone is done when all of them are "
        f"closed with `evidence:verified`.\n\n"
        + "\n\n".join(sections)
        + f"\n\nSource: [`.github/roadmap/`]({BLOB}/.github/roadmap) · [roadmap]({BLOB}/docs/00-product/roadmap.md)\n\n"
        f"{MARK.format('milestone-' + phase['key'])}\n"
    )


# --------------------------------------------------------------------------- sync


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-refresh", action="store_true")
    parser.add_argument(
        "--rewrite",
        action="append",
        default=[],
        metavar="KEY|all",
        help="regenerate title and body of existing items from the backlog (repeatable)",
    )
    parser.add_argument(
        "--close-stale-milestones",
        action="store_true",
        help="close open milestones that are no longer in roadmap.toml and have no open issues",
    )
    args = parser.parse_args()

    phases, milestones, items = load()
    validate(phases, milestones, items)
    keys = {i["key"] for i in items}
    rewrite_all = "all" in args.rewrite
    named = set(args.rewrite) - {"all"}
    if named - keys:
        raise SystemExit(f"--rewrite: unknown backlog keys {sorted(named - keys)}")
    phase_by_key = {p["key"]: p for p in phases}
    gh = client(args.repo)
    dry = args.dry_run

    # Milestones
    existing_ms = {m["title"]: m for m in gh.paginate(f"{gh.r}/milestones?state=all")}
    ms_number: dict[str, int] = {}
    for m in milestones:
        body = {
            "title": m["title"],
            "description": milestone_description(m, phase_by_key[m["phase"]]),
            "due_on": f"{m['due']}T23:59:59Z",
            "state": "open",
        }
        if m["title"] in existing_ms:
            ms_number[m["key"]] = existing_ms[m["title"]]["number"]
            if not dry:
                gh.patch(f"{gh.r}/milestones/{ms_number[m['key']]}", body)
            print(f"milestone {m['title']}: updated")
        elif dry:
            ms_number[m["key"]] = -1
            print(f"milestone {m['title']}: would create")
        else:
            ms_number[m["key"]] = gh.post(f"{gh.r}/milestones", body)["number"]
            print(f"milestone {m['title']}: created")

    # Existing roadmap issues, by marker
    numbers: dict[str, int] = {}
    existing: dict[str, dict] = {}
    for issue in gh.paginate(f"{gh.r}/issues?state=all"):
        found = MARK_RE.search(issue.get("body") or "")
        if found and "pull_request" not in issue:
            existing[found.group(1)] = issue
            numbers[found.group(1)] = issue["number"]
    orphans = sorted(k for k in existing if k not in keys and not k.startswith("milestone-"))
    if orphans:
        print(
            f"WARNING: issues whose keys are no longer in the backlog: {', '.join(f'{k} (#{numbers[k]})' for k in orphans)}"
        )

    created = moved = rewritten = 0
    for it in items:
        labels = [workbot.WORK_LABEL, f"area:{it['area']}"] + [f"gate:deploy-{g}" for g in it.get("gates", [])]
        target_ms = ms_number[it["milestone"]]
        if it["key"] in existing:
            issue = existing[it["key"]]
            n = issue["number"]
            have = {lb["name"] for lb in issue["labels"]}
            missing = [lb for lb in labels if lb not in have]
            stale = [lb for lb in have if lb.startswith(("gate:", "area:")) and lb not in labels]
            notes = []
            if missing:
                notes.append(f"added {missing}")
                if not dry:
                    gh.post(f"{gh.r}/issues/{n}/labels", {"labels": missing})
            for lb in stale:
                notes.append(f"removed {lb}")
                if not dry:
                    gh.delete(f"{gh.r}/issues/{n}/labels/{urllib.parse.quote(lb, safe='')}")
            if (issue.get("milestone") or {}).get("number") != target_ms:
                notes.append(f"moved to {it['milestone']}")
                moved += 1
                if not dry and target_ms > 0:
                    gh.patch(f"{gh.r}/issues/{n}", {"milestone": target_ms})
            # Prerequisites are defined earlier in the backlog, so their numbers are known here.
            body, title = work_body(it, numbers), it["title"]
            differs = issue["body"] != body or issue["title"] != title
            active = bool(have & ACTIVE)
            if differs and (it["key"] in named or (rewrite_all and not active)):
                notes.append("rewritten from backlog")
                rewritten += 1
                if not dry:
                    gh.patch(f"{gh.r}/issues/{n}", {"title": title, "body": body})
            elif differs:
                notes.append(
                    "differs from backlog" + (" (claimed: name it to rewrite)" if active and rewrite_all else "")
                )
            print(f"#{n} {it['key']}: exists" + (f", {', '.join(notes)}" if notes else ""))
            continue
        if dry:
            numbers[it["key"]] = -1
            print(f"{it['key']}: would create in {it['milestone']}")
            continue
        payload = {
            "title": it["title"],
            "body": work_body(it, numbers),
            "labels": labels,
            "milestone": target_ms,
            "type": "Task",
        }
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

    # Phase tracking issues (marker milestone-<phase key>, kept from the first roadmap version)
    for p in phases:
        key = f"milestone-{p['key']}"
        mine = [m for m in milestones if m["phase"] == p["key"]]
        body = tracking_body(p, mine, items, numbers, ms_number)
        title = f"{p['title']}: milestones and exit criteria"
        last_ms = ms_number[mine[-1]["key"]]
        if key in existing:
            print(f"#{numbers[key]} {key}: updated")
            if not dry:
                gh.patch(
                    f"{gh.r}/issues/{numbers[key]}",
                    {"title": title, "body": body, "milestone": last_ms, "assignees": [p["owner"]]},
                )
            continue
        if dry:
            print(f"{key}: would create")
            continue
        issue = gh.post(
            f"{gh.r}/issues",
            {
                "title": title,
                "body": body,
                "labels": ["kind:milestone"],
                "milestone": last_ms,
                "assignees": [p["owner"]],
            },
        )
        print(f"#{issue['number']} {key}: created")
        time.sleep(1)

    # Milestones that left the roadmap
    if args.close_stale_milestones:
        titles = {m["title"] for m in milestones}
        for m in gh.paginate(f"{gh.r}/milestones?state=open"):
            if m["title"] in titles:
                continue
            if m["open_issues"]:
                print(f"milestone {m['title']}: not in roadmap but has {m['open_issues']} open issues; left open")
                continue
            print(f"milestone {m['title']}: closed (no longer in roadmap)")
            if not dry:
                gh.patch(
                    f"{gh.r}/milestones/{m['number']}",
                    {
                        "state": "closed",
                        "description": (
                            "Superseded by the milestone ladder in .github/roadmap/roadmap.toml. "
                            + (m.get("description") or "")
                        )[:1000],
                    },
                )

    print(f"\n{created} created, {moved} moved, {rewritten} rewritten")
    if dry or args.no_refresh:
        return 0

    bot = workbot.Bot(gh, workbot.Config.load())
    for it in items:
        print(f"#{numbers[it['key']]} {it['key']}: {bot.refresh(numbers[it['key']])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
