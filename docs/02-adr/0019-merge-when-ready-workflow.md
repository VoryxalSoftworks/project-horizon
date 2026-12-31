# ADR-0019: Squash-merge green pull requests by workflow

| | |
|---|---|
| **Status** | Accepted |
| **Date** | 2026-12-12 |
| **Deciders** | Maintainers |
| **Related** | [Work management §6, §7, §9](../03-engineering/work-management.md#9-what-github-does-not-enforce-on-the-current-plan) · [AI contribution workflow §3–4](../03-engineering/ai-workflow.md#3-risk-tiers) · [`main` ruleset](../../.github/governance/rulesets/main.json) · [AGENTS.md rule 6](../../AGENTS.md) · [`merge-when-ready.yml`](../../.github/workflows/merge-when-ready.yml) |

## Context

Every pull request to `main` was squash-merged by a maintainer once it was green and reviewed. The merge was a manual click that added wait time after every check had already passed.

GitHub's native auto-merge (`allow_auto_merge`) cannot do this here:

- It is not offered on private repositories on GitHub Free.
- It relies on branch protection or rulesets to hold the merge until checks pass. On the current plan the `main` ruleset is refused ([work management §9](../03-engineering/work-management.md#9-what-github-does-not-enforce-on-the-current-plan)), so even where auto-merge is offered it would merge at once.

A workflow can merge instead, but two facts shape it:

- A merge made with `GITHUB_TOKEN` triggers no other workflow. `ci.yml`, `deploy.yml` and `roadmap-progress.yml` (push to `main`) and `workbot.yml` (PR closed, evidence) would silently stop running after an automated merge.
- With no ruleset, nothing else checks the required checks. The workflow is the only gate, so it must enforce them itself.

The first version of this ADR (proposed in #224) also required a maintainer's approval of the head commit. The maintainers dropped that requirement (#238): the human decisions that matter are already gates that a PR must pass before it can go green.

## Decision

The `merge-when-ready` workflow ([`tools/governance/merge_when_ready.py`](../../tools/governance/merge_when_ready.py)) squash-merges a pull request into `main` when **all** of these hold, and does nothing otherwise:

1. The PR targets `main`, is open, is not a draft and has no `merge:hold` label.
2. Every check on the head commit passed: every check run completed as `success`, `neutral` or `skipped`, and the newest status of each context is `success`. A re-run replaces the earlier run of the same name only within the same check suite, so a passing job of the same name in another workflow can't hide a failing one. Every required check of the `main` ruleset (`backend`, `workbot`, `docs`, `infra`, `secrets`, `preview`, `horizon/dependencies`, `horizon/approval`) is among them: `horizon/*` as commit statuses, the rest as check runs. The list is read from the ruleset file, so it cannot drift. The newest `ci` run of the head commit must also have succeeded: `ci` skips the jobs a change cannot affect, and a job that waits for another one has no check run yet, so the check runs alone don't show that nothing is left to run (#338).
3. The head branch is up to date with `main` (`strict_required_status_checks_policy`). If it is behind, the workflow does not merge it, and updates its branch when its turn comes (below).

**It keeps the others moving** (amended in #367; before, a pull request behind `main` or with a passing failure waited for a person). After its merges, in the same run:

- **Update.** The oldest pull request that waits only because it is behind `main` gets `main` merged into its branch, so its checks run again and it merges when they pass. One at a time: none is updated while another that can merge is up to date and being checked, for at most an hour. Drafts, `merge:hold` and forks are left alone. A branch that GitHub cannot update, because of a conflict, gives its turn to the next.
- **Restart.** When the first attempt of `ci`, `quickstart` or `workbot` on a head commit fails, times out or is cancelled, its failed jobs run once more. A second failure is left for a person and holds nobody up.
- **Notice** (#374). A pull request with a conflict or a second failure gets the label `needs:human` and one comment: the reason, and a request ready to paste into an AI agent. Its text never quotes the pull request, which anyone can write. The robot clears both when the problem is gone, and leaves alone a label that someone else set.

People keep control: merging by hand works at any time, whatever the checks say, and the workflow carries on from the new `main`. `merge:hold` keeps one pull request out of it. The repository variable `HORIZON_MERGE_ROBOT` set to `off` stops the merges, the updates and the restarts.

**No review approval is required.** The human decisions are made earlier:

- `horizon/approval` fails every Tier 2–3 change until `plan:approved` is on its work item ([AI workflow §3](../03-engineering/ai-workflow.md#3-risk-tiers)). A maintainer's login applies it. Since #628 their agent does so on the conditions of AGENTS.md rule 6, and a person has approved the plan only of what that rule keeps for them.
- `horizon/dependencies` fails unless the PR closes a work item claimed by its author whose prerequisites are done.
- Anyone can add `merge:hold` to keep a PR open, for a review or for timing. Removing it re-evaluates the PR.

The workflow runs on `workflow_run` (`ci`, `quickstart`, `CodeQL` and `workbot` completed), on `pull_request_target` (`labeled`, `unlabeled`, `ready_for_review`, `reopened`), every 6 hours and on dispatch. After another workflow its job starts only if that one can let a pull request move on: not after a push to `main`, nor after workbot handled an issue that was only opened or assigned. It reads that event from the start of workbot's `run-name`. It does not use `check_suite` or `status`: GitHub starts no workflow for check suites created by Actions, or for statuses posted with `GITHUB_TOKEN` such as workbot's `horizon/*`. Workbot's own completion covers those. The sweep is a safety net for a missed event (amended in #356: it ran every 15 minutes, which in a private repository costs 2,880 billed minutes a month, more than the Free plan includes). Each run re-reads the state of every open PR to `main` from the API, checks out the default branch only and never runs PR code. It merges with `merge_method: squash` and `sha` set to the head commit it checked, so a push between check and merge makes the merge fail instead of landing unchecked code.

It authenticates as a dedicated GitHub App through a short-lived installation token (`actions/create-github-app-token`), so the merge triggers `ci`, `deploy`, `roadmap-progress` and `workbot` like a human merge does. Without the App's variable and secret it merges nothing and says so in the run summary.

The App's token makes the updates too, so they start the checks. Restarts use the workflow's own `GITHUB_TOKEN` with `actions: write`. The App's token asks only for what merging needs (contents, pull requests, workflows and issues write; checks, statuses and actions read), whatever else the App holds. GitHub closes the issues a merged PR links with closing keywords (`Closes #n`) as the actor that merged it. Without Issues write it skips them and reports no error. So the first App merge (#241) left its issue #84 open until a human closed it (amended in #245).

The `main` ruleset's pull request rule is aligned with this decision: no approving review, no code-owner review, no last-push approval. Squash stays the only merge method, so the App's merges pass once the ruleset is enforced.

Agents never approve a review. They apply `plan:approved` and take a pull request out of draft on the conditions of AGENTS.md rule 6, and note it on the item as theirs. Changes to the rules themselves, against an ADR, with data that cannot be brought back, with a recurring cost, or to secrets and production need a maintainer's yes in the chat to that item, and so does a merge by hand (amended in #370 and #628). Otherwise only the App merges.

What this gives up: on most changes no person has read the plan before `main` has it. The checks, the reviewer agent, the note on each item and `merge:hold` are what is left, and a revert is the way back.

## Alternatives considered

| Option | Pros | Cons | Why not chosen |
|---|---|---|---|
| Keep manual merges | No new moving part | Green PRs wait for a click | Adds latency without adding judgement |
| GitHub native auto-merge | Built in, per PR opt-in | Not offered on private repos on Free; without a ruleset it would merge at once | Not available, and unsafe without enforcement |
| Workflow merging with `GITHUB_TOKEN` | No App or secret to manage | The merge triggers no deploy, no CI on `main` and no workbot evidence check | Breaks the delivery and evidence flow silently |
| Also require a maintainer's approval of the head commit (this ADR's first version) | A human reads every diff before `main` | Every PR waits for a reviewer, Tier 1 included; the plan was already approved for Tier 2–3 | Dropped by the maintainers in #238; `merge:hold` keeps the option per PR |
| GitHub's merge queue | Built in, tests several at once | Needs a rule that stops direct merges | Merging by hand must stay possible when something breaks |
| Upgrade to GitHub Team and use rulesets + native auto-merge | Enforced by GitHub, no custom code | Recurring cost | Preferred long-term; this ADR covers the gap until then |

## Consequences

- **Positive:** a green PR lands within minutes with no human click. The ruleset's required checks are enforced by code even on the Free plan.
- **Negative:** code reaches `main` without anyone reading the final diff. A Tier 1 change (docs, tests, a module's internals) needs no human at all, and a Tier 2–3 change is checked against its approved plan only by CI and the agent's own `reviewer`. A hand-written gate replaces GitHub's enforcement and can have bugs; it is covered by `tools/tests/test_merge_when_ready.py`. A GitHub App and its private key become one more secret to rotate. Each update costs one more run of the checks.
- **Residual risks:** the gate trusts what has write access. A PR can change `ci.yml` so that its own checks pass, and anyone with write can post a commit status. Neither is new: on the Free plan anyone with write can merge directly, and a PR that changes `.github/` is Tier 3, so it needs `plan:approved` first. `main` can also move between the up-to-date check and the merge. Runs are serialised and the App is the only merger, so the window is a few milliseconds; the ruleset's strict check closes it once enforced.
- **Follow-ups:**
  - A human creates the GitHub App with the permissions the token asks for, installs it on the repository and stores `MERGE_APP_ID` and `MERGE_APP_PRIVATE_KEY` (AGENTS.md rule 6, [work management §6](../03-engineering/work-management.md#6-delivery-path)).
  - Revisit when the organisation moves to GitHub Team: then turn on `allow_auto_merge` with the enforced ruleset and remove this workflow.
