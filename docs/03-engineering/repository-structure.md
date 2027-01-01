# Repository Structure

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-28 |
| **Related** | [ADR-0002](../02-adr/0002-modular-monolith.md) · [Coding standards](coding-standards.md) |

Horizon is a **monorepo**. Everything that ships together lives together: backend, frontend, Bridge Agent, infrastructure, docs. This document is the target layout. Directories are created as the code arrives.

---

## 1. Layout

```
.
├── apps/
│   ├── web/                      # React + TypeScript SPA
│   ├── console/                  # the internal admin console's SPA, for the Horizon team only (ADR-0031)
│   ├── portal/                   # the supplier portal's SPA, for people of a customer's suppliers (ADR-0036); in no image yet
│   └── bridge-agent/             # Go: on-premise data agent
├── backend/
│   ├── pyproject.toml            # uv workspace root; dependency groups per role
│   ├── src/horizon/
│   │   ├── core/                 # tenant context, db sessions, outbox, settings, telemetry
│   │   ├── modules/
│   │   │   ├── tenancy/
│   │   │   ├── identity/
│   │   │   ├── catalog/
│   │   │   ├── ingestion/
│   │   │   ├── forecasting/
│   │   │   ├── planning/
│   │   │   ├── sop/
│   │   │   ├── inventory/
│   │   │   ├── suppliers/        # forecasts for suppliers, and their people (ADR-0036)
│   │   │   ├── scenarios/
│   │   │   ├── copilot/
│   │   │   ├── notifications/
│   │   │   ├── webhooks/
│   │   │   ├── billing/
│   │   │   ├── trials/
│   │   │   └── audit/
│   │   ├── ml/                   # forecasting engine internals (models, backtest, selection)
│   │   ├── synthetic/            # deterministic synthetic demand data (make seed, tests, benchmarks, the sample data in the worker's image); never imported by production code
│   │   ├── benchmarks/           # benchmark harness (make bench); never imported by production code
│   │   ├── connectors/           # connector framework + per-ERP connectors
│   │   └── entrypoints/          # api.py, worker.py, ml.py, copilot.py
│   ├── src/horizon_gateway/      # ingestion gateway for Bridge Agents: separate image; imports only horizon.core + ingestion contracts
│   ├── src/horizon_console/      # internal admin console (ADR-0031): imports only horizon.core + tenancy, billing and audit contracts
│   ├── src/horizon_portal/       # supplier portal (ADR-0036): imports only horizon.core + suppliers contracts; in no image yet
│   ├── migrations/               # Alembic
│   ├── templates/module/         # the §2 module layout that `make module` copies
│   └── tests/
├── packages/
│   ├── api-client-ts/            # generated TypeScript client
│   ├── web-kit/                  # what the web apps share: design system, sign-in session, languages, API helpers
│   ├── sdk-python/               # generated public Python SDK
│   └── semantic-model/           # metric & dimension definitions (YAML, a file per version), shared by copilot and dashboards
├── ml-research/                  # notebooks & experiments; never imported by production code
├── benchmarks/                   # forecasting benchmark suite + datasets manifest (data in S3)
├── infra/
│   ├── terraform/
│   │   ├── bootstrap/{aws,oci}/  # one-time account setup per provider: state, CI identities, guardrails
│   │   ├── modules/              # one module per substrate: aws-environment, oci-compact-environment
│   │   └── envs/                 # one root module per environment (sandbox, dev, staging, production)
│   ├── helm/                     # charts per role
│   ├── environments/             # values per environment (sandbox, dev, staging, production…)
│   └── docker/                   # Dockerfiles, compose for local dev; the admin console's two have ignore files of their own
├── api/
│   ├── openapi.yaml              # committed contract, diffed in CI
│   ├── console.openapi.yaml      # the internal admin console's own contract, for its app only
│   └── portal.openapi.yaml       # the supplier portal's own contract, for its app only
├── tools/
│   ├── workbot/                  # claims, dependencies, evidence and deployment gates (GitHub Actions)
│   └── governance/               # applies teams, labels, environments, rulesets and the roadmap backlog; reports roadmap progress
├── docs/                         # this documentation; docs/status/ holds the generated roadmap progress report and dashboard
├── .claude/                      # Claude Code: project settings, skills (/work, /handoff), subagents
├── Makefile                      # task runner: `make help` lists setup, up, down, seed, bench, module, test, lint, fmt, check, api
├── package.json, pnpm-workspace.yaml  # root pnpm workspace (apps/*, packages/*)
├── .pre-commit-config.yaml       # optional local hooks (ruff, format, gitleaks, end-of-file)
├── AGENTS.md, CLAUDE.md          # agent instructions (area CLAUDE.md files in backend/, infra/, docs/, tools/)
└── .github/                      # workflows, templates, CODEOWNERS, governance/, roadmap/, workbot.toml
```

## 2. Module layout (backend)

Every module under `backend/src/horizon/modules/<name>/` follows the same shape:

```
<name>/
├── api.py            # PUBLIC interface: service functions + DTOs. The only file other modules may import.
├── domain/           # entities, value objects, domain services (pure, no I/O)
├── application/      # use cases orchestrating domain + repositories
├── infrastructure/   # repositories (PostgreSQL / ClickHouse), external clients
├── http/             # FastAPI routers (thin: validate → call application → map response)
├── workflows/        # Temporal workflows & activities
├── events.py         # domain events this module publishes
└── tests/
```

Create a module with `make module NAME=<snake_case name>` (or `uv run --project backend python tools/new_module.py <name>`). It copies [`backend/templates/module/`](../../backend/templates/module/) and fills in the name. It also fills one of today's placeholder packages, whose `__init__.py` holds only a docstring, and refuses to overwrite a module that has code. Module tests in `tests/` run with the rest of the backend tests.

Rules, enforced by `import-linter` in CI:

1. `modules.X` may import `modules.Y.api` only.
2. `domain/` imports nothing from `infrastructure/`, `http/`, `workflows/` or any framework (FastAPI, Starlette, Pydantic, SQLAlchemy, database and cloud clients), directly or through another package.
3. `core/` imports no module.
4. `ml-research/` is never imported by `backend/`.

Rules 1–3 are contracts in `[tool.importlinter]` of [`backend/pyproject.toml`](../../backend/pyproject.toml). `lint-imports` checks them in the CI `backend` job, in `tools/check.py backend` and in `make lint`. Rule 4 holds by construction: `ml-research/` is not a package on the backend's import path.

## 3. Ownership

[`CODEOWNERS`](../../.github/CODEOWNERS) maps directories to owning teams ([work management §1](work-management.md#1-roles)). Changes to `core/`, `modules/identity/`, `migrations/`, `infra/` and security-relevant code require approval from a code owner.
