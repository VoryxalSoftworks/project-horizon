"""Apply .github/governance to the repository: settings, teams, environments, labels, rulesets.

Idempotent. Anything GitHub refuses (plan limits, missing permissions) is reported as a
gap instead of failing the run, so the output is the list of what is NOT enforced.

    py tools/governance/apply_governance.py            # apply
    py tools/governance/apply_governance.py --only labels
"""

from __future__ import annotations

import argparse
import json
import tomllib
import urllib.parse

from _common import ROOT, Report, client, workbot

GOV = ROOT / ".github" / "governance"
GitHubError = workbot.GitHubError


def apply_repository(gh, cfg, rep: Report) -> None:
    try:
        gh.patch(gh.r, cfg["repository"])
        rep.ok(f"repository settings {sorted(cfg['repository'])}")
    except GitHubError as exc:
        rep.gap("repository settings", exc)


def team_id(gh, slug: str) -> int:
    return gh.get(f"/orgs/{gh.owner}/teams/{slug}")["id"]


def apply_teams(gh, cfg, rep: Report) -> None:
    for t in cfg["teams"]:
        slug = t["slug"]
        try:
            gh.get(f"/orgs/{gh.owner}/teams/{slug}")
        except GitHubError as exc:
            if exc.status != 404 or not t.get("create"):
                rep.gap(f"team {slug}", exc)
                continue
            gh.post(f"/orgs/{gh.owner}/teams", {"name": t["name"], "description": t["description"], "privacy": "closed"})
            rep.ok(f"team {slug} created")
        if t.get("create"):
            gh.patch(f"/orgs/{gh.owner}/teams/{slug}", {"name": t["name"], "description": t["description"]})
        for login in t.get("members", []):
            try:
                gh.request("PUT", f"/orgs/{gh.owner}/teams/{slug}/memberships/{login}", {"role": "maintainer"})
                rep.ok(f"team {slug} member {login}")
            except GitHubError as exc:
                rep.gap(f"team {slug} member {login}", exc)
        try:
            gh.request("PUT", f"/orgs/{gh.owner}/teams/{slug}/repos/{gh.repo}", {"permission": t["permission"]})
            rep.ok(f"team {slug} -> {t['permission']} on {gh.name}")
        except GitHubError as exc:
            rep.gap(f"team {slug} repository permission", exc)


def apply_environments(gh, cfg, rep: Report) -> None:
    for env in cfg["environments"]:
        name = env["name"]
        base = f"{gh.r}/environments/{urllib.parse.quote(name)}"
        body = {"deployment_branch_policy": {"protected_branches": False, "custom_branch_policies": True}}
        try:
            gh.request("PUT", base, body)
        except GitHubError as exc:
            rep.gap(f"environment {name}", exc)
            continue
        wanted = [(b, "branch") for b in env.get("branches", [])] + [(t, "tag") for t in env.get("tags", [])]
        existing = {(p["name"], p.get("type", "branch")): p["id"]
                    for p in gh.get(f"{base}/deployment-branch-policies").get("branch_policies", [])}
        for key in set(existing) - set(wanted):
            gh.delete(f"{base}/deployment-branch-policies/{existing[key]}")
        for name_, type_ in set(wanted) - set(existing):
            gh.post(f"{base}/deployment-branch-policies", {"name": name_, "type": type_})
        rep.ok(f"environment {name}: deployable only from " + ", ".join(f"{t} {n}" for n, t in wanted))
        if env.get("reviewers_team"):
            try:
                rid = team_id(gh, env["reviewers_team"])
                gh.request("PUT", base, {**body, "prevent_self_review": True,
                                         "reviewers": [{"type": "Team", "id": rid}]})
                rep.ok(f"environment {name}: required reviewers {env['reviewers_team']}")
            except GitHubError as exc:
                rep.gap(f"environment {name}: required reviewers {env['reviewers_team']}", exc)


def apply_labels(gh, cfg, rep: Report) -> None:
    existing = {l["name"]: l for l in gh.paginate(f"{gh.r}/labels")}
    for name, (color, description) in cfg["labels"].items():
        body = {"name": name, "color": color, "description": description[:100]}
        if name in existing:
            if existing[name]["color"] != color or (existing[name].get("description") or "") != body["description"]:
                gh.patch(f"{gh.r}/labels/{urllib.parse.quote(name)}", body)
        else:
            gh.post(f"{gh.r}/labels", body)
    rep.ok(f"{len(cfg['labels'])} labels")


def apply_rulesets(gh, rep: Report) -> None:
    try:
        existing = {r["name"]: r["id"] for r in gh.get(f"{gh.r}/rulesets")}
    except GitHubError as exc:
        existing = {}
        if exc.status != 403:
            raise
    for path in sorted((GOV / "rulesets").glob("*.json")):
        ruleset = json.loads(path.read_text(encoding="utf-8"))
        for actor in ruleset.get("bypass_actors", []):
            if isinstance(actor.get("actor_id"), str) and actor["actor_id"].startswith("@"):
                actor["actor_id"] = team_id(gh, actor["actor_id"][1:])
        try:
            if ruleset["name"] in existing:
                gh.request("PUT", f"{gh.r}/rulesets/{existing[ruleset['name']]}", ruleset)
            else:
                gh.post(f"{gh.r}/rulesets", ruleset)
            rep.ok(f"ruleset {ruleset['name']}")
        except GitHubError as exc:
            rep.gap(f"ruleset {ruleset['name']} ({path.name})", exc)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo")
    parser.add_argument("--only", choices=["repository", "teams", "environments", "labels", "rulesets"])
    args = parser.parse_args()
    gh = client(args.repo)
    cfg = tomllib.loads((GOV / "governance.toml").read_text(encoding="utf-8"))
    rep = Report()
    steps = {
        "repository": lambda: apply_repository(gh, cfg, rep),
        "teams": lambda: apply_teams(gh, cfg, rep),
        "environments": lambda: apply_environments(gh, cfg, rep),
        "labels": lambda: apply_labels(gh, cfg, rep),
        "rulesets": lambda: apply_rulesets(gh, rep),
    }
    for name, step in steps.items():
        if args.only in (None, name):
            print(f"[{name}]")
            step()
    return rep.summary()


if __name__ == "__main__":
    raise SystemExit(main())
