# ADR-0019: Squash-merge approved, green pull requests by workflow

| | |
|---|---|
| **Status** | Proposed |
| **Date** | 2026-12-12 |
| **Deciders** | Maintainers |
| **Related** | [Work management §7, §9](../03-engineering/work-management.md#9-what-github-does-not-enforce-on-the-current-plan) · [AI contribution workflow §2 step 11](../03-engineering/ai-workflow.md) · [`main` ruleset](../../.github/governance/rulesets/main.json) · [AGENTS.md rule 6](../../AGENTS.md) |

## Context

Every pull request to `main` is squash-merged by a maintainer once it is green and reviewed (CONTRIBUTING step 5, ai-workflow step 11). The merge itself is a manual click that adds wait time after the decision has already been made: the maintainer's approval is the real judgement, and the merge is bookkeeping.

GitHub's native auto-merge (`allow_auto_merge`) cannot do this here:

- It is not offered on private repositories on GitHub Free.
- It relies on branch protection or rulesets to hold the merge until checks and reviews pass. On the current plan the `main` ruleset is refused ([work management §9](../03-engineering/work-management.md#9-what-github-does-not-enforce-on-the-current-plan)), so even where auto-merge is offered it would merge at once.

A workflow can merge instead, but two facts shape it:

- A merge made with `GITHUB_TOKEN` triggers no other workflow. `deploy.yml` and `ci.yml` (push to `main`) and `workbot.yml` (issue closed, PR closed, evidence) would silently stop running after an automated merge.
- With no ruleset, nothing else checks reviews or required checks. The workflow is the only gate, so it must enforce the ruleset itself.

## Decision

Add a `merge-when-ready` workflow that squash-merges a pull request into `main` when **all** of these hold, and does nothing otherwise:

1. The PR targets `main`, is open, is not a draft and has no `merge:hold` label.
2. Every required check of the `main` ruleset (`backend`, `workbot`, `docs`, `infra`, `secrets`, `preview`, `horizon/dependencies`, `horizon/approval`) succeeded on the head commit.
3. A member of `horizon-maintainers` who is not the author and not an agent login (`agent_logins` in `.github/workbot.toml`) approved the **head commit**. Approvals of earlier commits don't count (the ruleset's `require_last_push_approval`).
4. No review requests changes, and every review thread is resolved.
5. The head branch is up to date with `main` (`strict_required_status_checks_policy`). If it is behind, the workflow does not merge and does not update the branch.

It runs on `pull_request_review` (submitted), `check_suite` (completed), `status` and `pull_request` (`labeled`, `unlabeled`, `ready_for_review`), and re-reads the PR state from the API at run time instead of trusting the event payload. It merges with `merge_method: squash` and `sha` set to the head commit it checked, so a push between check and merge makes the merge fail instead of landing unchecked code.

It authenticates as a dedicated GitHub App (contents write, pull requests write; no administration, no environments) through a short-lived installation token, so that the merge triggers `ci`, `deploy` and `workbot` like a human merge does.

The decision to merge stays human: **a maintainer's approval is the merge decision**, and the workflow only performs it. Agents still never approve or merge.

## Alternatives considered

| Option | Pros | Cons | Why not chosen |
|---|---|---|---|
| Keep manual merges (current rule) | No new moving part | Approved PRs wait for a second click | Adds latency without adding judgement |
| GitHub native auto-merge | Built in, per PR opt-in | Not offered on private repos on Free; without a ruleset it would merge at once | Not available, and unsafe without enforcement |
| Workflow merging with `GITHUB_TOKEN` | No App or secret to manage | The merge triggers no deploy, no CI on `main` and no workbot evidence check | Breaks the delivery and evidence flow silently |
| Merge on green checks alone, no approval | Fastest | Unreviewed code reaches `main`; agents could ship their own PRs | Removes the human decision the governance relies on |
| Upgrade to GitHub Team and use rulesets + native auto-merge | Enforced by GitHub, no custom code | Recurring cost | Preferred long-term; this ADR covers the gap until then |

## Consequences

- **Positive:** an approved, green PR lands without waiting for a second click. The ruleset's conditions are now checked by code even on the Free plan, which is stricter than today's manual practice.
- **Negative:** a hand-written gate replaces GitHub's enforcement and can have bugs; it needs tests like workbot's. A GitHub App and its private key become one more secret to rotate. Approving now means merging, so reviewers must approve only when they want the change in `main` now (or add `merge:hold`).
- **Follow-ups:**
  - Amend AGENTS.md rule 6 ("merge" becomes "approve for merge"), CONTRIBUTING step 5, ai-workflow step 11 and work-management §7 and §9.
  - A human creates the GitHub App, installs it on the repository and stores its credentials as secrets (AGENTS.md rule 6).
  - Add the `merge:hold` label to `.github/governance/governance.toml`.
  - Revisit when the organisation moves to GitHub Team: then turn on `allow_auto_merge` with the enforced ruleset and remove this workflow.
