"""Contribution calendar: who did what on each of the last 30 days (docs/03-engineering/work-management.md §10).

Called by roadmap_progress.py: it fills `activity` in roadmap-progress.json, which the dashboard draws.

Counted per day and GitHub login:
    commits      non-merge commits of pull requests, open, merged or closed, and commits pushed straight to
                 main, by author date. The squash commit of a pull request is not counted again, and a commit
                 that is in several pull requests, stacked or rebased, counts once, for the lowest number
    prs_opened   pull requests opened
    reviews      pull requests of other people reviewed (one per pull request and day)
    prs_merged   pull requests merged, for their author
    items_done   work items closed with `evidence:verified`, for the owner the leaderboard credits
The page adds the first three into the day's number; the merge robot sets the dates of the last two.

A commit is credited to the login GitHub links to it, else to the pull request's author. Days are split in
Brasília time. Bots are left out, and people appear by GitHub login only.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable, Iterator
from typing import Any

import leaderboard
from _common import workbot

WINDOW_DAYS = leaderboard.WINDOW_DAYS
COUNTS = ("commits", "prs_opened", "reviews", "prs_merged", "items_done")
# America/Sao_Paulo has had no daylight saving since 2019; a fixed offset needs no time zone database.
BRASILIA = dt.timezone(dt.timedelta(hours=-3))

# No list inside a commit: GitHub charges the hourly limit for each commit's list, about 50 times the price.
COMMIT_FIELDS = "oid messageHeadline authoredDate parents{totalCount} author{user{login}}"
PRS_QUERY = """query($o:String!,$n:String!,$after:String){repository(owner:$o,name:$n){
  pullRequests(first:50,after:$after,orderBy:{field:UPDATED_AT,direction:DESC}){
    pageInfo{hasNextPage endCursor}
    nodes{number updatedAt createdAt mergedAt mergeCommit{oid} author{__typename login}
      reviews(first:100){pageInfo{hasNextPage} nodes{author{__typename login} submittedAt state}}
      commits(first:100){pageInfo{hasNextPage endCursor} nodes{commit{%s}}}}}}}""" % COMMIT_FIELDS
COMMITS_QUERY = """query($o:String!,$n:String!,$i:Int!,$after:String){repository(owner:$o,name:$n){
  pullRequest(number:$i){commits(first:100,after:$after){
    pageInfo{hasNextPage endCursor} nodes{commit{%s}}}}}}""" % COMMIT_FIELDS
MAIN_QUERY = """query($o:String!,$n:String!,$since:GitTimestamp!,$after:String){repository(owner:$o,name:$n){
  defaultBranchRef{target{... on Commit{history(first:100,after:$after,since:$since){
    pageInfo{hasNextPage endCursor} nodes{%s}}}}}}}""" % COMMIT_FIELDS


def day_of(timestamp: str) -> dt.date:
    return workbot.parse_time(timestamp).astimezone(BRASILIA).date()


def window(as_of: str) -> list[dt.date]:
    """The last WINDOW_DAYS dates, oldest first. The last one is the day of `as_of`, so it is partial."""
    last = day_of(as_of)
    return [last - dt.timedelta(days=n) for n in reversed(range(WINDOW_DAYS))]


# --------------------------------------------------------------------------- collecting (GitHub)


def _login(actor: dict | None) -> str:
    """The actor's login. GraphQL gives a bot's without the `[bot]` that is_bot() looks for."""
    actor = actor or {}
    login = actor.get("login") or ""
    return f"{login}[bot]" if actor.get("__typename") == "Bot" and not login.endswith("[bot]") else login


def _commit(node: dict) -> dict:
    return {
        "oid": node["oid"],
        "title": node["messageHeadline"],
        "authored_at": node["authoredDate"],
        "author": _login((node["author"] or {}).get("user")),
        "parents": node["parents"]["totalCount"],
    }


def _pull(gh: Any, node: dict) -> dict:
    leaderboard._warn_if_full(node["reviews"], "hasNextPage", f"PR #{node['number']} reviews")
    page = node["commits"]
    commits = [_commit(c["commit"]) for c in page["nodes"]]
    while page["pageInfo"]["hasNextPage"]:
        found = gh.graphql(COMMITS_QUERY, o=gh.owner, n=gh.name, i=node["number"], after=page["pageInfo"]["endCursor"])
        page = found["repository"]["pullRequest"]["commits"]
        commits += [_commit(c["commit"]) for c in page["nodes"]]
    return {
        "number": node["number"],
        "author": _login(node["author"]),
        "created_at": node["createdAt"],
        "merged_at": node["mergedAt"],
        "merge_oid": (node["mergeCommit"] or {}).get("oid"),
        "reviews": [
            {"author": _login(r["author"]), "submitted_at": r["submittedAt"], "state": r["state"]}
            for r in node["reviews"]["nodes"]
        ],
        "commits": commits,
    }


def collect(gh: Any, *, as_of: str) -> dict[str, list[dict]]:
    """The pull requests touched since the window began, with their commits, and main's commits since then."""
    start = dt.datetime.combine(window(as_of)[0], dt.time(), BRASILIA).astimezone(dt.UTC)
    prs: dict[int, dict] = {}  # by number: a pull request updated during the listing can be on two pages
    after = None
    while True:
        page = gh.graphql(PRS_QUERY, o=gh.owner, n=gh.name, after=after)["repository"]["pullRequests"]
        recent = [p for p in page["nodes"] if workbot.parse_time(p["updatedAt"]) >= start]
        for p in recent:
            if p["number"] not in prs:
                prs[p["number"]] = _pull(gh, p)
        if len(recent) < len(page["nodes"]) or not page["pageInfo"]["hasNextPage"]:
            break
        after = page["pageInfo"]["endCursor"]
    main: list[dict] = []
    after = None
    since = start.strftime("%Y-%m-%dT%H:%M:%SZ")
    while True:
        found = gh.graphql(MAIN_QUERY, o=gh.owner, n=gh.name, since=since, after=after)
        history = found["repository"]["defaultBranchRef"]["target"]["history"]
        main += [_commit(c) for c in history["nodes"]]
        if not history["pageInfo"]["hasNextPage"]:
            return {"prs": list(prs.values()), "main": main}
        after = history["pageInfo"]["endCursor"]


# --------------------------------------------------------------------------- counting (pure)


def _commits(prs: list[dict], main: list[dict]) -> Iterator[tuple[str, str]]:
    """(login, author time) of each commit that counts."""
    squashes = {p["merge_oid"] for p in prs}
    found = [(c, p["author"]) for p in prs for c in p["commits"]] + [(c, "") for c in main]
    seen: set[Any] = set()
    for commit, fallback in found:
        if commit["oid"] in squashes:  # on main, or in a pull request whose branch took in main
            continue
        # A rebase changes the sha and keeps the author time and the title.
        same = {commit["oid"], (commit["authored_at"], commit["title"])}
        if commit["parents"] < 2 and not seen & same:
            yield commit["author"] or fallback, commit["authored_at"]
        seen |= same


def _events(raw: dict[str, list[dict]], items: Iterable[dict]) -> Iterator[tuple[str, str, str | None]]:
    """(count, login, time) of everything that happened, in or out of the window, bots included."""
    prs = sorted(raw["prs"], key=lambda p: p["number"])
    for login, at in _commits(prs, raw["main"]):
        yield "commits", login, at
    for p in prs:
        yield "prs_opened", p["author"], p["created_at"]
        yield "prs_merged", p["author"], p["merged_at"]
        reviews = {
            (r["author"], day_of(r["submitted_at"])): r["submitted_at"]
            for r in p["reviews"]
            if r["state"] in leaderboard.COUNTED_REVIEWS and r["author"] != p["author"]
        }
        for (login, _), at in reviews.items():
            yield "reviews", login, at
    for item in items:
        yield "items_done", item["owner"], item["closed_at"]


def calendar(raw: dict[str, list[dict]], items: Iterable[dict], *, as_of: str) -> dict[str, Any]:
    """The page's data. `raw` is collect()'s; `items` are the leaderboard's verified items."""
    days: dict[dt.date, dict[str, dict[str, int]]] = {day: {} for day in window(as_of)}
    for count, login, at in _events(raw, items):
        if at is None or leaderboard.is_bot(login) or day_of(at) not in days:
            continue
        days[day_of(at)].setdefault(login, dict.fromkeys(COUNTS, 0))[count] += 1
    return {
        "window_days": WINDOW_DAYS,
        "days": [{"date": day.isoformat(), "people": dict(sorted(people.items()))} for day, people in days.items()],
    }
