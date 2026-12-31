# Contributing

Thanks for working on Horizon. This repository is private and proprietary to Voryxal Softworks.

The full rules are in [Work management](docs/03-engineering/work-management.md); this page is the short version.

## 1. Pick work

1. Find a work item labelled [`status:ready`](https://github.com/VoryxalSoftworks/project-horizon/issues?q=is%3Aopen+label%3Astatus%3Aready) in the current milestone. Blocked items show their prerequisites under *Prerequisites* and in GitHub's *blocked by* panel.
2. Comment `/claim`. You are now the single owner; the claim card on the issue shows your deadline.
3. Comment `/start` when you begin.

No suitable issue? Open one with the **Work item** form (outcome, acceptance criteria, prerequisites, completion evidence) and ask a maintainer to prioritise it. Every work item must be on the roadmap: a backlog entry and the milestone it belongs to ([work management §2](docs/03-engineering/work-management.md#every-work-item-is-on-the-roadmap)). Workbot refuses to claim an item that isn't.

## 2. Keep it alive: the 48-hour rule

Post an update at least every 48 hours. Each valid update resets the deadline:

```
/update
Changed: <what changed since the last update>
Next: <what you will do next>
Blockers: <none, or what blocks you>
Links: <PR, commit, run or issue links>
```

You get a reminder 12 hours before the deadline. If it passes, the claim is released and the issue goes back to Ready. Can't continue? `/release` it.

## 3. Open a pull request

1. Branch from `main`: `feat/<topic>`, `fix/<topic>`, `docs/<topic>`, `chore/<topic>`.
2. Use [Conventional Commits](https://www.conventionalcommits.org/).
3. Write `Closes #<issue>` in the PR description. The `horizon/dependencies` check passes only if you own that issue and its prerequisites are done. The `horizon/approval` check passes for Tier 2–3 changes only once a maintainer, or their agent on the terms of [AGENTS.md rule 6](AGENTS.md), has applied `plan:approved` to the issue ([risk tiers](docs/03-engineering/ai-workflow.md#3-risk-tiers)). Run `uv run --project backend tools/check.py` before pushing.
4. Keep PRs small; fill in the template; update docs in the same PR. Significant decisions need an ADR ([template](docs/02-adr/template.md)).
5. When every check on the latest commit is green and the branch is up to date with `main`, the `merge-when-ready` workflow squash-merges the PR, usually within 15 minutes. No approval is needed. To keep a PR open, for a review or for timing, add the `merge:hold` label ([ADR-0019](docs/02-adr/0019-merge-when-ready-workflow.md)).

### Your checks run on your PC

The `ci` and `quickstart` checks of your pull requests run on your own PC. When your AI agent claims an issue or opens a pull request, it installs the service that does it, tells you so, and repairs it if it stops. If one step needs you, such as turning on WSL2, it says which. Working without an agent? `make setup` offers the same.

The service runs code from your pull requests on your PC: read [the risk](docs/04-operations/self-hosted-runner.md#the-risk). To remove it for good, run `uv run --no-project tools/runner/enrol.py --remove`. Without it, or while your PC is off, an admin's PC runs your checks after 10 minutes.

### Optional: pre-commit

[`.pre-commit-config.yaml`](.pre-commit-config.yaml) runs ruff (lint), the ruff formatter, gitleaks and an end-of-file fixer on every commit. It's optional: CI runs the same checks, so skipping the hooks never lets anything through. To enable them, run `uvx pre-commit install` once. To run them on every file, use `uvx pre-commit run --all-files`.

## 4. Done means proven

Closing an issue is not enough: workbot checks its **completion evidence** (a merged PR with green checks, on the PR itself or [later on `main`](docs/03-engineering/work-management.md#5-dependencies-and-completion-evidence), a successful named workflow run, or a maintainer's `/accept`). Only then does it get `evidence:verified` and unblock its dependents. Without evidence the issue is reopened.

## 5. Releases

Merges to `main` deploy to `sandbox` (zero-cost, OCI). Once AWS delivery is enabled, the same image then goes to `dev` and `staging`, each behind a gate and smoke checks. Production deploys only from a `v*` tag created by a maintainer, for a commit already live on staging. See [development workflow §4](docs/03-engineering/development-workflow.md#4-releases).

**Never put customer, design-partner or personal data in `sandbox`**, not even anonymised. It holds synthetic and public benchmark data only ([hosting substrates §8.4](docs/01-architecture/13-hosting-substrates-and-sandbox.md#84-data)).

## 6. AI agents

Most work is done by AI agents through the same commands and gates. Operators run Claude Code with `/work <issue>`; risk tiers decide when a human approves the plan or reviews the diff; green PRs are merged by the `merge-when-ready` workflow; agents never merge by hand, tag, approve or apply infrastructure. See the [AI contribution workflow](docs/03-engineering/ai-workflow.md) and [AGENTS.md](AGENTS.md).

## Documentation style

- Write in plain, direct English. Short sentences. Define terms on first use or link to the [glossary](docs/glossary.md).
- Each document starts with a metadata table (status, last reviewed, related documents).
- Diagrams are Mermaid, embedded in Markdown.
- Mark assumptions and estimates as such.

## Security

Never commit secrets or customer data. Report vulnerabilities as described in [SECURITY.md](SECURITY.md).
