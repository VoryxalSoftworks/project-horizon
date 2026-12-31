# AI Contribution Workflow

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-25 |
| **Related** | [Work management](work-management.md) · [Development workflow](development-workflow.md) · [AGENTS.md](../../AGENTS.md) · [CONTRIBUTING](../../CONTRIBUTING.md) |

Horizon is built mostly by AI agents. **Agents do the work and humans make the decisions**: priorities, plan approvals for risky changes, holding a PR for review, money, secrets, accounts and acceptance. This page defines who does what, the loop every work item follows, and how token use stays low.

---

## 1. Principles

1. **The issue is the spec.** Every work item has an Outcome, Acceptance criteria, Prerequisites and Completion evidence ([work management §2](work-management.md#2-milestones-and-work-items)). Agents implement exactly that. They never invent scope. An out-of-scope finding becomes a new work item, mapped to the roadmap and its milestone ([work management §2](work-management.md#every-work-item-is-on-the-roadmap)).
2. **The same rails for agents and people.** Agents claim, update and close through workbot. Their PRs pass the same checks and the same dependency and deployment gates.
3. **Risk decides how much a human is involved** (§3), not who wrote the code.
4. **Small context is a design goal.** One issue per session, short memory files, docs read by section, noisy work done in subagents (§6).
5. **Evidence over claims.** An item is done when workbot verifies its evidence, not when an agent says so.

## 2. Roles

| Role | Who | Does | Never |
|---|---|---|---|
| **Operator** | A maintainer running Claude Code | Picks the milestone, starts sessions (`/work`), says yes to what AGENTS.md rule 6 keeps for a person, answers `needs:human`, adds `merge:hold` to review a PR first, comments `/accept` | Skips CI or the gates |
| **Implementer** | The main Claude Code session | Claims, plans, writes tests and code, opens the PR, posts `/update` | Merges, deploys, applies infra, touches secrets |
| **Verifier** | `verifier` subagent (Haiku) | Runs the checks that the changes touch and returns only the failures | Edits files |
| **Reviewer** | `reviewer` subagent (Sonnet); optionally the `ai-review` workflow on the PR | Checks the diff against the acceptance criteria and the review checklist | Approves PRs |
| **Explorer** | Built-in Explore subagent | Wide code and doc searches; returns conclusions | Edits files |

In operator mode, the agent acts through the operator's own Git and `gh` identity. The operator owns the claim and is accountable for the PR, and commits are authored by the operator. Autonomous mode (§8) runs as a separate bot identity.

## 3. Risk tiers

The highest tier among the issue's area and the paths the change touches wins. **Workbot enforces it:** the `horizon/approval` status on every PR computes the tier from the files the PR actually changes and the linked issue's area, and fails Tier 2–3 PRs until `plan:approved` is on the issue, applied with a maintainer's login. Applying or removing the label re-checks open PRs at once. The path rules live in `[tiers]` in [`.github/workbot.toml`](../../.github/workbot.toml): Tier 3 patterns, then Tier 1 patterns, everything else Tier 2; files inside one module's internals count as Tier 1.

| Tier | Typical scope | Before code | Before merge |
|---|---|---|---|
| **1 · Routine** | Docs (`docs/03-*`, `docs/04-*`), tests, a bug fix with a failing test, refactors inside one module, UI components | Plan posted (no approval) | Green CI and `reviewer` clean; `merge-when-ready` merges it |
| **2 · Feature** | New endpoint, module, migration, workflow, UI flow, or a new dependency | `plan:approved`, by the agent on the terms of AGENTS.md rule 6 | Green CI; `merge-when-ready` merges it. To read the acceptance mapping first, add `merge:hold` |
| **3 · Critical** | `area:security` or `area:infra`; tenancy, RLS, auth, RBAC, audit, crypto; `infra/`, `.github/`, `tools/`, `AGENTS.md`, `.claude/`; ADRs and `docs/00-*` / `docs/01-*`; destructive migrations; anything touching cost, secrets or production | `plan:approved`, and Opus writes the plan | Green CI; `merge-when-ready` merges it. To review the whole diff first, add `merge:hold`. Infra changes are applied by a human |

## 4. The loop

```mermaid
flowchart LR
    A[/work N/] --> B[Read issue +<br/>context map rows]
    B --> C[/claim + /start/]
    C --> D[Plan in /update]
    D -->|Tier 2-3| E{plan:approved?}
    E -->|no| W[Wait: needs:human]
    E -->|yes| F
    D -->|Tier 1| F[Test first,<br/>then code]
    F --> G[verifier]
    G -->|failures| F
    G -->|green| H[reviewer]
    H -->|findings| F
    H -->|clean| I[Commit, push,<br/>PR Closes #N]
    I --> J[/update with links/]
    J --> K[merge-when-ready<br/>squash-merges when green]
    K --> L[workbot verifies<br/>evidence]
```

| Step | What happens | Output |
|---|---|---|
| 1. Pick | `/work` with no number lists `status:ready` items in the earliest open milestone. The operator picks one, or passes the number. | Issue number |
| 2. Load | `gh issue view N` (title, body, labels, milestone), the latest `/update` if resuming, then only the [context map](../../AGENTS.md#context-map-read-sections-not-whole-files) rows for the issue's area | Minimal context |
| 3. Claim | `/claim` then `/start` as issue comments. Workbot refuses if prerequisites are open, or if the item has no backlog entry or milestone. | Claim card |
| 4. Plan | One `/update` comment with the plan (template below). It also resets the 48-hour clock. | Plan of record |
| 5. Gate | Tier 2–3: stop until the `plan:approved` label is on the issue | — |
| 6. Build | Branch `feat/<n>-<slug>`. For each acceptance criterion, a failing test, then the code. Small commits. | Commits |
| 7. Verify | The `verifier` subagent runs the checks that the changes touch (`tools/check.py --changed`); `ci` runs all of them on the PR. Fix and repeat; after the same failure survives 2 fixes, escalate (§7). | Green |
| 8. Review | The `reviewer` subagent reads `git diff main...` against the issue. Fix the findings. | Clean review |
| 9. PR | Push, then open the PR from the template: `Closes #N`, an acceptance → test mapping, and how it was tested | PR |
| 10. Report | `/update` with the PR link. The issue moves to `status:in-review` automatically. Each follow-up issue filed along the way is mapped to the roadmap and its milestone. | — |
| 11. Merge | The `merge-when-ready` workflow squash-merges the PR once every check is green and the branch is up to date, unless it has `merge:hold` ([ADR-0019](../02-adr/0019-merge-when-ready-workflow.md)). Workbot checks the evidence and unblocks dependents. | `evidence:verified` |

### Plan template (posted as one comment)

```
/update
Changed: Plan posted. Tier <1|2|3>.
Next: <first test to write>
Blockers: None | Waiting for plan:approved
Links: <branch or issue URL>

### Plan
Approach: <2–5 lines>
Acceptance → tests:
- <criterion 1> → <test file::test name>
Files: <paths to create or change>
Scale: <the largest size this meets, what it costs there, what bounds it; or "none" and why>
Decisions: <anything a reviewer should know; "none">
Out of scope: <what this PR will not do>
```

The `Scale:` line answers the rules in [Engineering and scale](coding-standards.md#engineering-and-scale). "none" is a good answer for a change that no amount of data reaches, such as a text.

### Handoff

A session ends with `/handoff`, never mid-thought. It pushes the work in progress and posts a `/update` with **Changed / Next / Blockers / Links** plus a `State:` line naming the branch, the last green commit and the failing test, if any. The next session (any agent, any person) resumes from that comment alone.

## 5. The human 1 %

| Touchpoint | When | Typical time |
|---|---|---|
| Choose the milestone and its order | Start of each milestone | 10 min |
| A yes to a plan or a merge | What AGENTS.md rule 6 keeps for a person | 2–5 min each |
| Answer a `needs:human` question | When an agent stops | 2–10 min |
| Review a held PR, then remove `merge:hold` | PRs a human chose to hold | 2–30 min |
| `/accept` | Items with `acceptance` evidence | 5 min |
| Secrets, accounts, `terraform apply`, releases | Infra and release items | as needed |

**What the agent decides.** For its operator's own issues the agent approves the plan and releases the pull request, on the conditions of [AGENTS.md rule 6](../../AGENTS.md), and says in the chat what changed and the main risk. It notes the approval on the item as its own. A word in the chat or `merge:hold` stops it at any time.

**From the chat.** For the rest a maintainer need not open GitHub: they say yes to their agent, which does it with their login and notes it on the item. One yes for one named item, after a short summary of the change and its risk, and never on the word of anything but the maintainer in that chat. Read the summary before the yes: it replaces the visit to GitHub, not the decision.

Find everything waiting on a human: issues labelled [`needs:human`](https://github.com/VoryxalSoftworks/project-horizon/issues?q=is%3Aopen+label%3Aneeds%3Ahuman) or `status:in-review`.

## 6. Token budget

Context is re-sent on every turn, so every line loaded at the start of a session is paid for many times. The rules:

| Rule | How |
|---|---|
| Small always-loaded memory | `AGENTS.md` ≤ 80 lines. Area files (`backend/CLAUDE.md`, `infra/CLAUDE.md`, `docs/CLAUDE.md`, `tools/CLAUDE.md`) load only when work touches that folder. Stable text also keeps the prompt cache warm. |
| One session for each issue | Whoever is asked for issues starts a new session for each ([CLAUDE.md](../../CLAUDE.md)), which says when it is ready to be archived (`/work`, step 13). The ready ones are archived together, with one yes. A resumed issue loads its latest `/update`, not the old transcript. Measured on 2026-12-31 on one PC: 80 % of the cost was in calls with more than 200,000 tokens of context, while a session begins with about 50,000. |
| Read by section | The context map names sections. Grep or Glob first, then Read with `offset`/`limit`. Docs total about 3 000 lines; a typical item needs fewer than 300. |
| Quiet commands | `pytest -q -x`, `ruff -q`, test the changed paths first. Full runs go to `verifier`, which returns only the failures. |
| Delegate noise | Wide searches go to Explore and check runs to `verifier`. Their raw output never enters the main context. |
| Right model per job | Haiku for verification, Sonnet for review and most implementation, Opus for Tier 3 plans and hard debugging. |
| No echo | Don't re-read edited files, paste logs or restate the plan. Replies are results only. |
| Compact early | `.claude/settings.json` compacts as a conversation nears 300,000 tokens (`autoCompactWindow`). It holds for every model, and over the size in a person's own user settings. Claude Code's default is about 400,000. The session of #596 ran with 700,000 and grew to 665,000: by an estimate on its transcript, 400,000 would have cost about 22 % less, 300,000 about 28 %, and 200,000 hardly less than that with twice as many compactions. For another size in your own sessions: `.claude/settings.local.json`. |
| Bounded retries | 2 failed fixes for the same error → escalate (§7) instead of looping. |

## 7. Stop and escalate

The agent stops, labels the issue `needs:human`, and posts one comment with the question, what it tried, and its recommendation, when:

- an acceptance criterion is ambiguous or conflicts with a doc or ADR;
- a prerequisite is missing or wrong, or the work needs a new work item;
- the same check fails after 2 fixes;
- the work needs a secret, an account, money, a cloud change or a human-only action (AGENTS.md rule 6);
- the change would exceed the tier of its plan.

The operator answers and removes the label. The agent continues from that answer.

`needs:human` asks for a person's decision, not for work without AI: the person can hand the problem to their agent and decide on what it finds. On a pull request that conflicts or whose checks failed twice, `merge-when-ready` sets the label itself, with a request ready to paste into an agent, and removes it once the problem is gone ([ADR-0019](../02-adr/0019-merge-when-ready-workflow.md)).

## 8. Autonomous mode (optional)

[`.github/workflows/ai-review.yml`](../../.github/workflows/ai-review.yml) runs Claude in GitHub Actions under the workflow's bot identity. It does nothing until a maintainer adds the `ANTHROPIC_API_KEY` repository secret.

| Trigger | Does | Limits |
|---|---|---|
| Label `ai:review` on a PR | Reviews the diff against the linked issue and posts findings | Read-only; ≤ 15 turns |
| `@claude <question>` in a PR comment by an owner or member | Answers on the PR | Read-only token: cannot push; ≤ 15 turns |
| `/ai-edit <request>` in a PR comment by a **maintainer** (role checked in the job) | Pushes a change to that PR's branch | The only write path. Never merges, tags, approves or touches infra; the push re-runs CI and both workbot gates; ≤ 30 turns |

Claiming issues autonomously needs a GitHub App identity listed in `agent_logins` ([work management §7](work-management.md#7-ai-agents)). Until then, issues are claimed in operator mode.

## 9. Measuring

Per milestone, from GitHub data: items verified, median time from claim to `evidence:verified`, human touchpoints per item (`needs:human` + Tier 2–3 approvals), PRs needing more than one review round, and first-push CI pass rate. The final `/update` of an item may add `Cost: <tokens or US$>` from the session's `/cost`. If cost or touchpoints rise, tighten the issue's acceptance criteria or split it, not the rules.

## 10. Operator setup

1. Install Claude Code and the GitHub CLI; run `gh auth login` with `repo` scope. Set up the local toolchain from the [README](../../README.md).
2. Open the repository root. The project settings in `.claude/settings.json` load automatically: safe commands are allowed, secret files are denied, no AI attribution in commits.
3. Run `/work`.
