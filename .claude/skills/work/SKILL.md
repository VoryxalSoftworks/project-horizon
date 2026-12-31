---
name: work
description: Take a Horizon work item from claim to pull request, following docs/03-engineering/ai-workflow.md §4.
argument-hint: "[issue number]"
disable-model-invocation: true
---

Run the loop for issue `$ARGUMENTS`. Post comments through stdin (`printf '/claim' | gh issue comment N --body-file -`) so Git Bash doesn't rewrite the leading slash.

1. **Pick.** If no number was given, list candidates and ask the operator to choose:
   `gh issue list -l status:ready -l kind:work --json number,title,milestone --jq 'sort_by(.milestone.title, .number) | .[:5][] | "#\(.number) [\(.milestone.title)] \(.title)"'`
2. **Load.** `gh issue view N --json title,body,labels,milestone,assignees`. If the issue is already yours, also read only the latest `/update`:
   `gh issue view N --json comments --jq '[.comments[] | select(.body | startswith("/update"))] | last | .body'`
   Then read only the AGENTS.md context-map rows for its `area:` label.
3. **Claim.** If it isn't yours: comment `/claim`, then `/start`. Wait for workbot with `gh run watch $(gh run list -w workbot.yml -L1 --json databaseId --jq '.[0].databaseId')`. Confirm you are the assignee. If refused, report why and stop.
   Look for work that somebody began: `git ls-remote origin "refs/heads/wip/N-*"`. If there is some, read the last `/update`, fetch it and make your branch from it (`git switch -c feat/N-<slug> origin/wip/N-<slug>`, the same slug). Join `main` before you go on.
   Right after the claim, run `uv run --no-project tools/runner/enrol.py --auto` in the background (AGENTS.md rule 1): it sets up this person's CI runner. Pass on what it prints; don't wait for it.
4. **Tier.** Take the highest of: the issue's area (`security` or `infra` → 3) and the paths you will touch (ai-workflow §3).
5. **Plan.** Post one comment using the plan template in ai-workflow §4. Map every acceptance criterion to a test, and fill in `Scale:` from coding-standards "Engineering and scale".
6. **Gate.** For Tier 2–3, stop unless `plan:approved` is on the issue. Tell the operator in a few plain lines what the plan changes and its main risk. If AGENTS.md rule 6 lets you decide, apply the label, note it on the issue and go on. If it keeps the change for a person, ask: "Do you approve the plan of #N?", and apply the label on their yes.
7. **Build.** `git switch -c feat/N-<slug> main`. For each criterion, write the failing test, then the code. Commit in small Conventional Commits with no AI trailers, and early: each commit is saved on GitHub (AGENTS.md rule 1), and what is not committed is lost when this PC goes off. Update docs in the same branch.
8. **Verify.** Delegate to the `verifier` subagent. It checks what the branch changes; `ci` runs everything on the PR. For a backend change start `postgres clickhouse minio temporal` first, or the tests that compare the database with a list are skipped, and stop them when no other session uses them. Fix what it reports. If the same failure survives 2 fixes, label `needs:human`, post the diagnosis and stop.
9. **Review.** Delegate to the `reviewer` subagent with the issue number. Fix every finding marked must-fix. The PR leaves draft only then, on the terms of AGENTS.md rule 6.
10. **PR.** `git push -u origin HEAD`, then open the PR, with `--draft` while the diff is still being reviewed (`ci` runs on drafts), from `.github/PULL_REQUEST_TEMPLATE.md` with `gh pr create --title "<type>(<scope>): <summary>" --body-file <file>`. Include `Closes #N` and the acceptance → test mapping.
11. **Follow-ups.** Each out-of-scope finding becomes a `kind:work` issue mapped to the roadmap (work-management §2 "Every work item is on the roadmap"): file it with `--milestone "<title>"` and a body ending in `<!-- roadmap:<key> -->`, and add the matching entry to `.github/roadmap/backlog/items/<key>.toml` in this branch or a PR of its own.
12. **Report.** Post a `/update` with the PR link. Tell the operator in 3 lines or fewer: the PR URL, the tier, and anything needing their eyes.
13. **Close.** Stay until the PR is merged: fix what `ci` or a conflict asks for. Then check all of these:
    - workbot has written that the completion evidence is verified, and the issue is closed;
    - `git status --short` is empty, and no commit of the branch is missing from the merged PR;
    - each follow-up is an issue, and no question to the operator is open.
    If all hold, say in one line what was delivered, and "ready to archive". If another session started this one, stop there: it archives the ready ones together, with one yes (CLAUDE.md). Otherwise ask the operator, and on their yes call `archive_session` with `self`, in the desktop app. Archive, never delete: an archived session costs nothing and can be opened again. If one does not hold, stay and say which.
