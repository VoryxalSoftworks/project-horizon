# Work Management

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-12 |
| **Related** | [CONTRIBUTING](../../CONTRIBUTING.md) · [Development workflow](development-workflow.md) · [Roadmap](../00-product/roadmap.md) · [Infrastructure §4–5](../01-architecture/11-infrastructure.md#4-environments) |

How roadmap work is planned, owned, tracked, proven done and released. The rules are enforced by **workbot** (`tools/workbot/workbot.py`, run by `.github/workflows/workbot*.yml`) and by GitHub environments. Where GitHub cannot enforce a rule on the current plan, §9 says so.

---

## 1. Roles

| Role | Who | Can |
|---|---|---|
| **Maintainer** | Team `horizon-maintainers` (repository role `maintain`) | Everything a contributor can, plus: merge to `main` by hand (green PRs merge on their own, §6), accept evidence (`/accept`), claim for someone else, release anyone's claim, approve production releases, exempt a PR from linking an issue |
| **Contributor** | Teams `software-engineering`, `data-analytics-bi`, `cloud-devops`, `monitoring-operation` (role `write`) | Claim and own work items, push branches, open PRs, review PRs in their area |
| **Agent** | Team `horizon-agents` (role `write`) or a GitHub App listed in `.github/workbot.toml` | Same as a contributor, through structured commands only (§7). Never code owner, reviewer of record, merger or release approver |
| **Reader** | Role `read` | Comment; cannot claim |

Ownership of areas (who reviews, who is asked first):

| Area | Owning team | Paths (see [`CODEOWNERS`](../../.github/CODEOWNERS)) |
|---|---|---|
| Platform, data, integrations, planning, copilot, frontend | `software-engineering` | `backend/`, `frontend/`, `docs/03-engineering/` |
| Forecasting, inventory, ML benchmarks | `data-analytics-bi` | `backend/src/horizon/forecasting/`, `inventory/`, `ml/`, `benchmarks/` |
| Infrastructure, delivery | `cloud-devops` | `infra/`, `.github/workflows/` (with maintainers) |
| Operations, observability | `monitoring-operation` | `docs/04-operations/` |
| Architecture, product, security, governance | `horizon-maintainers` | `docs/00-product/`, `docs/02-adr/`, `.github/governance/`, `tools/workbot/` |

The org team `open-source` has no role in this private repository.

## 2. Milestones and work items

The roadmap lives in [`.github/roadmap/`](../../.github/roadmap/) and is synced to GitHub with `tools/governance/sync_roadmap.py`:

| File | Holds |
|---|---|
| `roadmap.toml` | Phases and their milestones (owner, due date, goal, exit criteria) |
| `backlog/items/<key>.toml` | One work item, assigned to a milestone: a file for each, named after its key, so two branches never conflict |
| `backlog/phase-N.toml` | The work items from before, by phase. They stay where they are; new ones do not go there |

Work is organised as **phase → milestone → work item**:

- **Phase** = a stage of the [roadmap](../00-product/roadmap.md#2-phases) (Foundations, Trusted Forecast, …). Each phase has one tracking issue (label `kind:milestone`, assigned to its owner) that lists its milestones and links every exit criterion to the work item whose evidence proves it.
- **Milestone** = a GitHub milestone, a shippable step that climbs the environment ladder (for example *M0.1 Local foundation*, *M0.6 Sandbox foundation*). Its description names the **owner** (accountable person), the **due date** and the **exit criteria**. A milestone is done when all of its exit-criterion items are closed with `evidence:verified`.

To re-plan, edit the files in a PR, then run `sync_roadmap.py --dry-run`, and after merge `sync_roadmap.py` (add `--rewrite all` to push changed scope to unclaimed issues). Keys are never reused; an item that is dropped is closed by hand as *not planned*.
- **Work item** = an issue created from the *Work item* form (label `kind:work`). It has:
  - **Outcome**: what is true when it is done.
  - **Acceptance criteria**: checkable statements.
  - **Prerequisites**: `#numbers` of work items that must be done first. Workbot mirrors them into GitHub's native *blocked by* links.
  - **Completion evidence**: what proves it is done (§5).

### Every work item is on the roadmap

Every `kind:work` issue has a backlog entry and sits in the milestone that entry names. The progress report, the milestone pages and `/work`'s picker only see work that is mapped. Workbot enforces this: it refuses `/claim` on a work item without a `<!-- roadmap:<key> -->` marker or without a milestone, and says what is missing.

A new work item gets onto the roadmap in one of two ways:

- **Planned work.** Add `backlog/items/<key>.toml`: a new key, the milestone, the area, the outcome, the acceptance criteria and the prerequisites as keys. After merge, `sync_roadmap.py` creates the issue with its marker and milestone.
- **An issue filed by hand**, such as an out-of-scope finding or a follow-up from a review. File it with the *Work item* form, put it in its milestone, and append `<!-- roadmap:<key> -->` to its body at once. Then add its file to `backlog/items/`, in the PR that found it or in a PR of its own. Add the marker before the next sync, or the sync will create a duplicate issue.

To pick the milestone, choose the one whose goal the item serves and whose prerequisites it shares. A follow-up usually joins the milestone of the work it hardens, or a later one, rather than reopening a milestone that is done. Keys are never reused.

### Status

Each open work item has exactly one status label, kept by workbot:

| Label | Meaning | Who sets it |
|---|---|---|
| `status:blocked` | A prerequisite is not done | workbot |
| `status:ready` | Prerequisites done, nobody owns it: claim it | workbot |
| `status:claimed` | Owned; the 48-hour clock runs | workbot on `/claim` |
| `status:in-progress` | The owner is working on it | owner via `/start` (or the label, if allowed) |
| `status:in-review` | A linked, non-draft PR is open, or the work is merged and only its evidence or `/accept` is missing (§5) | workbot |

Views: filter issues by `label:status:ready`, `label:status:blocked`, etc., or by milestone. Each claimed issue has a **claim card** comment (owner, claimed at, last update, deadline) that workbot edits in place.

## 3. Claiming

```
/claim            take the issue
/claim @login     (maintainers) assign it to someone
/start            move it to In Progress
/release          give it back (optional reason on the same line)
```

- **One accountable owner.** The claim is an atomic Git reference `refs/claims/issue-<n>` created through the API. Two simultaneous `/claim`s race on creating that ref; GitHub accepts exactly one, and the loser is told who owns the issue. The assignee always mirrors the lock: assignments that don't match it are reverted.
- A claim is refused when the issue is not a work item, the claimer's role is below `write`, a prerequisite is not done, or someone already owns it.

## 4. The 48-hour rule

- A claim has a **rolling 48-hour deadline** from the claim.
- A **substantive update** by the owner resets it. It must contain what changed, what's next, blockers and at least one link:

  ```
  /update
  Changed: loader now validates column types; tests added
  Next: wire the DQ report endpoint
  Blockers: none
  Links: #123, https://github.com/VoryxalSoftworks/project-horizon/pull/130
  ```

  Workbot reacts 👍 and moves the deadline, or replies with what is missing (the deadline does not move). Updates by anyone other than the owner never count.
- **Reminder:** 12 hours before the deadline the owner is mentioned in a reminder (once per deadline).
- **Expiry:** at the deadline the sweep, which runs every 6 hours, releases the claim, removes the assignee, records the reason on the claim card and in a comment, and returns the issue to `status:ready`, or `status:blocked` if a prerequisite has since regressed, or `status:in-review` if its work is merged and waits for evidence.

### The work so far

The commits of an issue's branch are on GitHub from the first one, as `wip/<number>-<slug>` ([`tools/save_work.py`](../../tools/save_work.py)): Claude Code sends them after each commit and at the end of a turn, and any other agent or person runs the command. The branch has no pull request and starts no checks. The repository is public, so every commit is scanned for secrets first; with a finding, or without gitleaks and Docker, nothing is sent and the agent says so. What is not committed stays on the PC.

When a claim expires or is released, workbot's comment names the branch, and whoever claims the issue goes on from there. The tool never overwrites commits that somebody else put on it. Workbot removes the branch once the issue is done.

## 5. Dependencies and completion evidence

A prerequisite is **done** only when it is closed as completed **and** carries `evidence:verified`. Workbot adds that label when the issue is closed and its evidence checks out; otherwise it reopens the issue and says why.

| Evidence | Checked by workbot |
|---|---|
| `merged-pr` | A merged PR closes the issue and every check on its head commit passed. The robots' own runs don't count (workbot's `handle` and the `merge` of merge-when-ready): the merge starts them on that commit while the evidence is being read. If those checks did not all pass, `main` can prove the item instead (below) |
| `workflow-run` | A successful run of the named workflow (`workflow: infra-staging.yml`) on the default branch, after the issue was opened. Link specific runs with `/evidence <run URL>` |
| `acceptance` | A maintainer commented `/accept` (they verified the outcome by hand) |

Example: *provision staging* (#4) needs `workflow-run` of `infra-staging.yml`, which only succeeds when `terraform apply` and the cluster smoke checks succeed.

**Proven on `main`.** A PR merged by hand can land before its checks finish, and code can land inside another item's PR. The checks on the PR's head commit then never turn green, so workbot accepts `merged-pr` evidence from `main` when all of these hold:

- the commit that closed the issue came from a merged PR: the PR that closes it, or one whose squash commit says `Closes #n`;
- the newest commit of `main` whose `ci` run for the push succeeded contains that commit. Such a run proves every job for that commit: it runs a job unless the merged PR already passed it with the same files, or the change cannot affect it and the parent commit is green ([development workflow §3](development-workflow.md#3-ci-pipeline-github-actions)). One step runs only on PRs: the check for breaking changes in the API contract, so look at `api/openapi.yaml` yourself when a hand-merged PR changed it;
- if several PRs closed the issue, this is true of each of them;
- the merge gates hold now, since a hand merge can skip them: every prerequisite is done, and a Tier 2–3 change has `plan:approved`.

Workbot checks this when an issue is closed. If `ci` has not passed on `main` by then, it reopens the issue and names what is missing, and the sweep closes it once the evidence is there (below). As with any evidence, workbot does not read the acceptance criteria: leave an issue with work left open.

**Read again.** Evidence can come after the closing, and a closing can happen while workbot does not run. So the sweep, every 6 hours, reads the evidence of two kinds of item again, by the same rules:

- an open item that workbot itself reopened: it is closed and verified once the evidence exists, `/accept` included. Until then nothing is written. An item that a person reopened stays open;
- a closed item without `evidence:verified`, unless it was closed as *not planned*: it is verified, or reopened with the reason.

Dependencies are enforced at four points:

| Point | Enforcement |
|---|---|
| Claim | `/claim` refused while a prerequisite is not done |
| In Progress | `/start` refused; a manually added `status:in-progress` label is reverted with a comment |
| Merge | The `horizon/dependencies` commit status fails unless the PR closes a work item **claimed by the PR author** whose prerequisites are done. It is recomputed whenever a prerequisite changes. PRs with no work item need `governance:no-issue` applied by a maintainer. A second status, `horizon/approval`, fails Tier 2–3 changes until a maintainer applies `plan:approved` to the work item ([AI contribution workflow §3](ai-workflow.md#3-risk-tiers)) |
| Deployment | `deploy.yml` runs a gate before each environment: every issue labelled `gate:deploy-<env>` must be done, the commit must already be live on the previous environment, and production needs a `v*` tag pushed by a maintainer |

## 6. Delivery path

```mermaid
flowchart LR
    A[/claim/] --> B[branch + PR<br/>Closes #n]
    B --> C{PR checks<br/>ci + horizon/dependencies<br/>+ horizon/approval}
    C -->|all green, up to date,<br/>no merge:hold| D[merge-when-ready<br/>squash-merges to main]
    D --> E[build image once<br/>by digest]
    E --> F[gate → dev<br/>helm --atomic + smoke]
    F --> G[gate → staging<br/>same digest + smoke]
    G --> H[tag v* by maintainer]
    H --> I[gate → production<br/>same digest + smoke]
```

- **PR checks** (`ci.yml`): backend lint / format / types / tests, workbot tests, docs links, `terraform fmt` + `validate`, Helm lint, gitleaks, and a **preview** deployment of the built image to a throwaway kind cluster with the same smoke checks as the cloud environments. A job that the changed files cannot affect is skipped, and counts as green ([development workflow](development-workflow.md)).
- **Merge** (`merge-when-ready.yml`, [ADR-0019](../02-adr/0019-merge-when-ready-workflow.md)): squash-merges every open PR to `main` that isn't a draft, has no `merge:hold` label, is up to date with `main`, and whose head commit passed every check, the ruleset's required ones among them. No review approval is needed: Tier 2–3 PRs can't pass `horizon/approval` without `plan:approved`. It runs when `ci`, `quickstart`, CodeQL or `workbot` finishes, when a PR is labelled or made ready, and every 6 hours in case an event was missed. It merges as a GitHub App, so the merge starts `ci`, `deploy`, `roadmap-progress` and `workbot` like a human merge. It also updates the branch of the oldest PR that is only behind `main`, one at a time, and restarts the failed jobs of `ci`, `quickstart` and `workbot` once. You can merge by hand at any time; it carries on from there. To stop it altogether, an admin sets the repository variable `HORIZON_MERGE_ROBOT` to `off`. To review a PR before it lands, add `merge:hold`; remove it to let the PR merge.
- **Infrastructure** (`infra-<env>.yml` → `_infra.yml`): Terraform apply through the `infra-<env>` environment, then cluster smoke checks.
- **Deployments** (`deploy.yml` → `_deploy.yml`): gate, OIDC to AWS (no stored cloud keys), the migration Job, one `helm upgrade --atomic` of every role (automatic rollback), then `infra/scripts/smoke.sh` verifies each role: the api's health, readiness, commit and environment, every worker container ready without restarts, and the web app with its commit.
- **Environment permissions**: `dev` and `staging` deploy only from `main`; `production` only from `v*` tags. Each AWS role trusts exactly one GitHub environment (`infra/terraform/bootstrap`).
- **Secrets**: no cloud keys in GitHub. Environment-scoped secrets only (`GHCR_PULL_TOKEN`), apart from the merge App's key below; application secrets come from AWS Secrets Manager. gitleaks runs on every PR.
- Until Argo CD and Argo Rollouts are installed (Phase 0 infrastructure work), the rollout is push-based Helm with `--atomic`, and the canary in [infrastructure §5](../01-architecture/11-infrastructure.md#5-infrastructure-as-code-and-delivery) is not yet active. The gates and promotion by digest are already the target behaviour.

### The merge App

Until a maintainer sets it up, `merge-when-ready` merges nothing and says so in its run summary. These are GitHub settings and secrets, so a maintainer does them (AGENTS.md rule 6):

1. **Create the App.** *Organisation settings → Developer settings → GitHub Apps → New GitHub App*, for example `horizon-merge`, with no webhook. Repository permissions: *Contents*, *Pull requests*, *Workflows* and *Issues* read and write, *Checks*, *Commit statuses* and *Actions* read. Merging a PR that changes `.github/workflows/` needs *Workflows*. GitHub closes the PR's linked issues (`Closes #n`) as the App, so without *Issues* they stay open. No other permission, and no *Administration* or *Environments*.
2. **Install it** on this repository only.
3. **Store its credentials.** *Settings → Secrets and variables → Actions*: the variable `MERGE_APP_ID` (the App ID) and the secret `MERGE_APP_PRIVATE_KEY` (a private key generated on the App's page). Rotate the key like any other secret.
4. **Create the `merge:hold` label**: `py tools/governance/apply_governance.py`.
5. **Add a permission to the existing App.** When the token asks for a new permission, as *Issues* did in #245, grant it before the workflow change merges. Otherwise the token step fails and nothing merges. On the App's page, *Permissions & events*: set the permission and save. Then *Organisation settings → GitHub Apps → horizon-merge → Configure*: review and accept the new permission request on the installation.
6. **Check it.** *Actions → merge-when-ready → Run workflow*. The run summary lists every open PR to `main` as merged or waiting, with the reason.

## 7. AI agents

Agents follow the same flow as people, with a narrower identity and a fuller audit trail. The day-to-day loop, risk tiers and token rules are in the [AI contribution workflow](ai-workflow.md).

- **Operator mode.** A maintainer runs Claude Code on their machine. The agent acts through that maintainer's identity, and the maintainer owns the claim and is accountable for the PR. The rules below on identity apply to autonomous agents.

- **Identity.** Each agent runs as a GitHub App (preferred; short-lived installation tokens, permissions: contents write, issues write, pull requests write, no administration, no environments) or as a machine user in `horizon-agents`. App logins are listed in `agent_logins` in `.github/workbot.toml`. Never use a person's token.
- **Structured work.** Agents pick only `status:ready` items, claim with `/claim`, post `/update` in the format of §4 at least every 48 hours, and open PRs that say `Closes #n`. PRs from agents are labelled `agent-authored`.
- **Audit.** Every claim, update, release, expiry and gate decision is a comment, a label event or a commit status on GitHub; the claim lock commit records who claimed and when.
- **Limits.** Agents never approve PRs, push tags, run `infra-*` workflows or approve deployments. They approve plans and take pull requests out of draft on the conditions of [AGENTS.md rule 6](../../AGENTS.md), and merge by hand only after a maintainer's yes in the chat to that PR. The `merge-when-ready` App merges green PRs (§6); a human maintainer releases. `horizon-agents` is not a code owner, so an agent's review cannot satisfy code-owner review.

## 8. Verification

`tools/workbot/test_workbot.py` covers parsing, concurrent claims, refusals, the 48-hour clock, dependency gates, deployment gates and event dispatch against a fake GitHub. The clock can be simulated on one issue through `workbot-sweep` (`simulate_now` + `issue`, maintainers only).

Live verification on 2026-12-10, on sandbox issues labelled [`verification`](https://github.com/VoryxalSoftworks/project-horizon/issues?q=label%3Averification):

| Scenario | Expected | Observed |
|---|---|---|
| Two `/claim`s posted in the same second | One owner, one lock; the other told who owns it | [#62](https://github.com/VoryxalSoftworks/project-horizon/issues/62): one lock ref, one assignee, second claim answered “already claimed” |
| `/update` without what changed or a link | Rejected, deadline unchanged | [#62](https://github.com/VoryxalSoftworks/project-horizon/issues/62): rejected with the missing fields |
| Sweep 11 h before the deadline | One reminder to the owner | [run](https://github.com/VoryxalSoftworks/project-horizon/actions/runs/48471850617): reminder posted once |
| Valid `/update` | Deadline reset to 48 h after it | [#62](https://github.com/VoryxalSoftworks/project-horizon/issues/62): 👍 and claim card deadline moved |
| Sweep after the original deadline but before the reset one | Claim kept | [run](https://github.com/VoryxalSoftworks/project-horizon/actions/runs/48471951208) |
| Sweep after the reset deadline | Released, reason recorded, back to Ready | [run](https://github.com/VoryxalSoftworks/project-horizon/actions/runs/48471989571): unassigned, lock deleted, card “expired”, `status:ready` |
| `/claim` on an issue with an open prerequisite | Refused, stays Blocked | [#61](https://github.com/VoryxalSoftworks/project-horizon/issues/61): refused, lists ⛔ #60 |
| Manual `status:in-progress` label / manual assignment without a claim | Reverted | [#61](https://github.com/VoryxalSoftworks/project-horizon/issues/61): both reverted with a comment |
| PR closing an unclaimed issue with an open prerequisite | `horizon/dependencies` fails | [PR #63](https://github.com/VoryxalSoftworks/project-horizon/pull/63): failure, both reasons listed |
| Prerequisite closed without its evidence | Reopened | [#60](https://github.com/VoryxalSoftworks/project-horizon/issues/60): reopened, “needs `/accept`” |
| Prerequisite closed after a maintainer `/accept` | `evidence:verified`; dependent becomes Ready; PR gate re-evaluated | [#60](https://github.com/VoryxalSoftworks/project-horizon/issues/60) verified → [#61](https://github.com/VoryxalSoftworks/project-horizon/issues/61) Ready; PR status updated without a push |
| Claim + PR on the now-ready issue | All checks green | [PR #63](https://github.com/VoryxalSoftworks/project-horizon/pull/63): `ci` (backend, workbot, docs, infra, secrets, preview) and `horizon/dependencies` pass |
| Merge of that PR | Issue closed with verified `merged-pr` evidence; claim card “Done”; lock removed | [#61](https://github.com/VoryxalSoftworks/project-horizon/issues/61): verified after `/evidence`. The first check on close failed because the workflow token lacked `checks: read` (fixed in `009c279`) |
| Push to `main` → deploy | Image built once; `dev` refused until its gate items are done | [run](https://github.com/VoryxalSoftworks/project-horizon/actions/runs/48472600294): build ✅, gate ⛔ #3, #5 |
| Dispatch staging deploy | Refused: not live on dev, gate items open | [run](https://github.com/VoryxalSoftworks/project-horizon/actions/runs/48473018146): ⛔ not deployed to dev, ⛔ #4, #5 |
| Dispatch production deploy from `main` | Refused: not a tag, not live on staging, gate items open | [run](https://github.com/VoryxalSoftworks/project-horizon/actions/runs/48472628717) |
| Run `infra-staging` from a feature branch | Refused by the environment's branch policy | [run](https://github.com/VoryxalSoftworks/project-horizon/actions/runs/48472632567): “not allowed to deploy to infra-staging due to environment protection rules” |
| Run `infra-staging` from `main` | Stops before touching AWS while the account is not bootstrapped | [run](https://github.com/VoryxalSoftworks/project-horizon/actions/runs/48472636158): missing `AWS_INFRA_ROLE_ARN`, `TF_STATE_BUCKET`, `TF_LOCK_TABLE` |

Not verified live (no second account with repository access): a claim by a `read` user and a deployment triggered by a non-maintainer. Both are covered by unit tests (`test_read_only_user_cannot_claim`, `test_deploy_gate`).


## 9. What GitHub does not enforce on the current plan

The organisation is on GitHub Free and the repository is private. These controls are configured as code but **refused by GitHub** until the plan changes (`py tools/governance/apply_governance.py` reports them):

| Control | Status | Mitigation now | To enable |
|---|---|---|---|
| Required PR checks, no direct pushes to `main`, squash only (`.github/governance/rulesets/main.json`; no review required, ADR-0019) | Not enforced (rulesets need Team or Pro) | Checks still run and are visible; `horizon/dependencies` fails loudly; `merge-when-ready` merges only PRs whose every check, the ruleset's required ones among them, passed and that are up to date (ADR-0019). Code-owner review is not required | Upgrade to GitHub Team, rerun `apply_governance.py` |
| Only maintainers create `v*` tags (`release-tags.json`) | Not enforced | Production gate rejects tags pushed by non-maintainers | Same |
| Required reviewers on `production`, `infra-staging`, `infra-production` | Not enforced (private repos need Enterprise for environment reviewers) | Branch / tag policies on every environment; actor role check in the deploy gate; AWS roles trust one environment each | GitHub Enterprise, or make the deploy gate the approval record |
| Agent merges | Agents with `write` could merge (no ruleset) | Agent App permissions exclude merging where possible; green PRs are merged by `merge-when-ready`, so no agent needs to; maintainers watch `agent-authored` PRs | Rulesets with bypass only for maintainers |
| Project board view | Not created (token lacks the `project` scope) | Status labels + milestones | `gh auth refresh -s project`, then create the board |

## 10. Roadmap progress

How far the roadmap is, per phase and milestone, and who finished the work, without counting issues by hand. You can read it in four places, all from one data file:

| File | What it is |
|---|---|
| [`docs/status/roadmap-progress.json`](../status/roadmap-progress.json) | The data. The other two are rendered from it alone. |
| [`docs/status/roadmap-progress.md`](../status/roadmap-progress.md) | The report: a table per phase and per milestone |
| [`docs/status/index.html`](../status/index.html) | The dashboard: a progress bar per phase and milestone, the leaderboard and the contribution calendar. It has no build step and makes no network requests: the JSON is inlined, so it opens from disk too. |
| [`docs/status/leaderboard.md`](../status/leaderboard.md) | The contributor leaderboard (below) |

`tools/governance/roadmap_progress.py` reads `.github/roadmap/` and every `kind:work` issue. It matches each issue to its backlog item by the `roadmap:<key>` marker and puts the item in one bucket:

| Bucket | Rule |
|---|---|
| Done | Closed with `evidence:verified` |
| In review | `status:in-review`, or closed without `evidence:verified` (the sweep settles those, §5) |
| In progress | `status:in-progress` or `status:claimed` |
| Ready | `status:ready` |
| Blocked | `status:blocked` |
| Untracked | No issue yet (run `sync_roadmap.py`), or an open issue with no status label |

Items closed as *not planned* are listed but left out of every total. **% complete = done / total.** The script only reads GitHub. It rewrites the files only when something besides the `as_of` time changed; the calendar's window moves every day. To run it locally (it uses your `gh` login):

```sh
py tools/governance/roadmap_progress.py
```

The **`roadmap-progress` workflow** runs it on every push to `main`, daily at 05:23 UTC, and on demand (*Actions → roadmap-progress → Run workflow*). It then deploys the `docs/` folder, with the fresh status files, to GitHub Pages. So the site shows `main` and the work items' state within one run of each merge, and the daily run catches issue changes that no merge brings. The workflow commits nothing and opens no PR: the copies in `docs/status/` on `main` change only when someone commits a local run. While Pages is off, or set to build from a branch, the deploy job is skipped and the run summary says why. The run doesn't fail.

### Contributor leaderboard

The same run fills `contributors` in the data file (`tools/governance/leaderboard.py`). It credits people for finished, checked work rather than volume:

- **Score.** Each `kind:work` issue closed as completed with `evidence:verified` scores its tier for its owner: Tier 1 = 1, Tier 2 = 2, Tier 3 = 3. Work items without a roadmap entry count too.
- **Owner.** The `owner` on workbot's latest claim card (§3). With no card, the author of the merged PR that closes the issue. With neither, for example an item a maintainer accepted directly, the item is not credited and the script prints a warning.
- **Tier.** Computed as the `horizon/approval` check does it ([AI workflow §3](ai-workflow.md#3-risk-tiers)): the tier of the files the merged closing PR changed, raised to 3 for `area:security` and `area:infra`. With no merged PR, the area rule alone.
- **Shown, not scored.** Merged PRs authored, and PRs reviewed (one per PR; your own PRs and pending reviews don't count).
- **Windows.** All time, and the last 30 days, by issue closed time, PR merge time and review time.
- **Who appears.** People only, by GitHub login: bots (`github-actions`, `dependabot`, any `[bot]` login) are left out.

Commits are authored by the operator even when an agent wrote the code (AGENTS.md rule 8), so agent-built work counts for the person who ran the agent.

Offline runs (`--issues FILE`, used by the tests) read no contributions unless `--contributions FILE` is also given, and then write an empty leaderboard: point `--out` elsewhere so the committed board is not overwritten. If an issue has more than 100 comments or a PR more than 100 reviews, the script reads the first page and prints a warning.

### Contribution calendar

The dashboard shows the last 30 days as one square per day, for everyone or for one person: hover, tap or focus a square for that day's counts. The same run fills `activity` in the data file (`tools/governance/activity.py`). It shows when work happened; the leaderboard shows what got finished. Neither measures effort.

- **The square's number.** Commits + pull requests opened + reviews. The four colours are equal steps up to the busiest day of the view, so they change with the person; the legend gives the numbers.
- **Shown, not added.** Pull requests merged and work items finished. The merge robot sets those dates, so they say little about when someone worked.
- **Commits.** Those of pull requests, open, merged or closed, and those pushed straight to `main`, by author date. Merge commits and the squash commit of a pull request don't count, and a commit that is in several pull requests, stacked or rebased, counts once.
- **Credit.** The login that GitHub linked to the commit; without one, the pull request's author. Co-authors get no separate credit. Work items go to the leaderboard's owner.
- **Reviews.** One per pull request and day. Your own pull requests and pending reviews don't count.
- **Days.** Split at midnight in Brasília. The last day is the day of the run, so it is partial.
- **Who appears.** Everyone with activity in the window, by GitHub login. Bots are left out.

### Operator steps

These are repository settings and secrets, so a maintainer does them (AGENTS.md rule 6):

1. **Deploy Pages from GitHub Actions.** *Settings → Pages → Build and deployment*: set *Source*: **GitHub Actions**. GitHub creates the `github-pages` environment, which accepts deployments from `main`. Then run the workflow once (*Run workflow*) instead of waiting for the next merge. The dashboard is at `<site URL>/status/`, and the site root forwards there. Pages on a private repository needs a paid plan (§9), and the site is public unless the plan is Enterprise, which can restrict it to members. Until then, open `docs/status/index.html` from a clone, or read the Markdown report on GitHub.
2. **Clean up the old PR flow.** The workflow used to propose its output as a PR. Close any open PR from the branch `bot/roadmap-progress` and delete that branch. Delete the secret `ROADMAP_PR_TOKEN` if it exists. You can untick *Settings → Actions → General → Allow GitHub Actions to create and approve pull requests* if nothing else needs it.
