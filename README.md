# Horizon — Demand Forecasting & Planning Platform

> **Horizon** is the working codename for Voryxal Softworks' B2B SaaS for demand forecasting, inventory optimization and S&OP. The name is a placeholder; it lives in this README, [`docs/glossary.md`](docs/glossary.md) and the UI copy, so changing it later is cheap.

[![CI](https://github.com/VoryxalSoftworks/project-horizon/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/VoryxalSoftworks/project-horizon/actions/workflows/ci.yml)
[![Quickstart](https://github.com/VoryxalSoftworks/project-horizon/actions/workflows/quickstart.yml/badge.svg?branch=main)](https://github.com/VoryxalSoftworks/project-horizon/actions/workflows/quickstart.yml)
[![Roadmap progress](https://github.com/VoryxalSoftworks/project-horizon/actions/workflows/roadmap-progress.yml/badge.svg)](https://github.com/VoryxalSoftworks/project-horizon/actions/workflows/roadmap-progress.yml)

**Status:** Phase 0, Foundations. M0.1 Local foundation is done; the current milestone is **M0.2 Data foundation**. Live numbers, regenerated daily from the roadmap and the work items:

| | |
|---|---|
| [Roadmap progress](docs/status/roadmap-progress.md) | % complete per phase and milestone |
| [Dashboard](docs/status/index.html) | The same data with a progress bar per phase and milestone, plus the leaderboard. A static page: open the file, or the GitHub Pages site once a maintainer enables it; on a private repository Pages needs a paid plan and makes the site public ([work management §10](docs/03-engineering/work-management.md#10-roadmap-progress)) |
| [Contributor leaderboard](docs/status/leaderboard.md) | Verified work items per person, weighted by risk tier |

---

## Quickstart

### What runs today

| Runs today | Arrives next |
|---|---|
| Backend skeleton (FastAPI, `/healthz`) with settings, logging, errors and a module template (`make module`); database migrations (`make migrate`); the platform-contract adapters; Temporal workflows and a worker (`make worker`); OpenTelemetry to a local Grafana; the local stack in Docker Compose (`make up`); the synthetic demand generator (`make seed`); the forecasting benchmark harness (`make bench`); the web app scaffold (`make web`); the shared check command and the root `make` task runner; the API image; CI with integration tests against real services; the contribution tooling (workbot, roadmap sync, roadmap progress and leaderboard) | The rest of **M0.2 Data foundation**: the data platform that ingestion, forecasting and planning build on. The [roadmap progress report](docs/status/roadmap-progress.md) lists what is done and what is left, milestone by milestone |

You need Git, [uv](https://docs.astral.sh/uv/) and Python 3.12, which uv installs if it's missing (`backend/.python-version`: the version of `ci` and the images). On macOS, LightGBM also needs the OpenMP library: `brew install libomp`. The same five commands work in bash, zsh and PowerShell on Linux, macOS and Windows; CI runs them on all three (macOS after each merge to `main`), and in PowerShell on Windows.

```bash
git clone https://github.com/VoryxalSoftworks/project-horizon.git
cd project-horizon
uv sync --project backend --all-groups --locked     # install the backend from the lock file
uv run --project backend tools/check.py             # every check; prints only failures
uv run --project backend uvicorn horizon.entrypoints.api:app --reload --app-dir backend/src
```

Then open <http://localhost:8000/healthz>; it answers `{"status":"ok"}`.

With GNU make installed, `make help` lists the shortcuts for the same actions (`make setup`, `make check`, `make test`, `make api` …). Make is optional; on Windows, install it with `winget install ezwinports.make`. To build the image CI ships: `docker build -f infra/docker/api.Dockerfile -t horizon-api .`

### Run it with synthetic data

Horizon never needs real data. This is the whole loop:

```bash
make up      # the local stack (below), its database roles and the lake bucket
make seed    # synthetic demand data, about 20 000 series (PROFILE=tiny for 200 series in seconds)
make api
```

For the web app, run `make web` next to `make api` and open <http://127.0.0.1:5173>; it needs Node 24 and pnpm ([apps/web](apps/web/README.md)).

`make seed` writes a deterministic dataset to the git-ignored `data/synthetic/` (without make: `uv run --project backend python -m horizon.synthetic --out data/synthetic`); once ingestion lands, it also loads that data into a demo tenant.

### Local stack

`make up` needs Docker. It starts these services, waits until each one is healthy, then creates the database roles and the lake bucket. Every port binds to `127.0.0.1` only.

| Service | Role | Address |
|---|---|---|
| PostgreSQL 16 | System of record | `localhost:5432` |
| ClickHouse | Analytical serving store | HTTP <http://localhost:8123>, native `localhost:9000` |
| Valkey | Cache | `localhost:6379` |
| MinIO | S3-API object storage (the lake) | S3 API <http://localhost:9900>, console <http://localhost:9901> |
| Temporal (dev server) | Workflows; `make worker` runs a worker | gRPC `localhost:7233`, UI <http://localhost:8233> |
| Keycloak | Identity (OIDC) | <http://localhost:8080> |
| Mailpit | SMTP sink: no mail leaves the machine | SMTP `localhost:1025`, UI <http://localhost:8025> |
| Grafana LGTM | Traces, logs and metrics from the API and workers | Grafana <http://localhost:3000>, OTLP `localhost:4317` (gRPC) and `localhost:4318` (HTTP) |

`make down` stops the stack and keeps its data; `make reset` wipes it. Then run `make migrate` to apply the database migrations. Credentials (local-only defaults), versions and memory use (limits total 5.9 GiB, about 1.7 GiB idle, so a 16 GB laptop is enough) are in [Development workflow §5](docs/03-engineering/development-workflow.md#local-stack).

### First workflow to try

Pick an issue labelled [`status:ready`](https://github.com/VoryxalSoftworks/project-horizon/issues?q=is%3Aopen+label%3Astatus%3Aready), comment `/claim`, and follow [Contributing](#contributing) below. With Claude Code, run `/work` ([AI contribution workflow](docs/03-engineering/ai-workflow.md)).

The rest of this README describes the **target** product and architecture. The [roadmap](docs/00-product/roadmap.md) says what is built when.

---

## What Horizon does

Horizon helps manufacturers and distributors answer three questions every week, with less spreadsheet work and better numbers than they have today:

1. **What will we sell?** Probabilistic demand forecasts per item, location, customer and channel, built and checked automatically.
2. **What should we stock and buy?** Safety stock, reorder points and purchase suggestions taken from the forecast's uncertainty, not from rules of thumb.
3. **What do we agree to do?** A structured S&OP cycle where sales, marketing, supply and finance adjust one shared plan. Every adjustment is measured for whether it helped.

The first market is **Brazil and Latin America**. The product ships in Portuguese first, with native connectors for the ERPs that market uses (TOTVS, SAP, Sankhya, Omie and others). The design is built to compete with **[Plannera](https://plannera.com/)**, the leading Brazilian S&OP vendor, by being faster to adopt, priced openly, more rigorous in its forecasting, and self-serve where Plannera depends on consultants.

---

## Read this first

If you have 15 minutes, read these four documents in this order:

1. [Product vision & positioning](docs/00-product/vision.md): who we serve and why we win.
2. [Competitive analysis: Plannera](docs/00-product/competitive-analysis.md): what we compete against, feature by feature.
3. [Architecture overview](docs/01-architecture/00-overview.md): the whole system on one page.
4. [Forecasting engine](docs/01-architecture/04-forecasting-engine.md): the core of the product.

---

## Documentation map

### 00 · Product
| Document | What it answers |
|---|---|
| [Vision & positioning](docs/00-product/vision.md) | Problem, customers, personas, value proposition, principles |
| [Competitive analysis](docs/00-product/competitive-analysis.md) | Plannera in depth; global incumbents; where we win |
| [Scope & roadmap](docs/00-product/roadmap.md) | Modules, phases, MVP definition, exit criteria |
| [Pricing & packaging](docs/00-product/pricing-and-packaging.md) | Tiers, value metric, metering requirements |

### 01 · Architecture
| Document | What it answers |
|---|---|
| [00 Overview](docs/01-architecture/00-overview.md) | System context, containers, principles, request and job flows |
| [01 Domain model](docs/01-architecture/01-domain-model.md) | Bounded contexts, canonical data model, entity relationships |
| [02 Data platform](docs/01-architecture/02-data-platform.md) | Ingestion, lake, serving store, schemas, data quality |
| [03 Integrations](docs/01-architecture/03-integrations.md) | ERP connectors, Bridge Agent, file upload, public API |
| [04 Forecasting engine](docs/01-architecture/04-forecasting-engine.md) | ML pipeline, model zoo, backtesting, selection, reconciliation |
| [05 Planning engine](docs/01-architecture/05-planning-engine.md) | Plan versions, hierarchical grid, adjustments, FVA, S&OP cycle |
| [06 Inventory optimization](docs/01-architecture/06-inventory-optimization.md) | Safety stock, reorder policies, replenishment, DRP |
| [07 AI copilot](docs/01-architecture/07-ai-copilot.md) | LLM agent, semantic layer, tools, guardrails, channels |
| [08 Multi-tenancy & security](docs/01-architecture/08-multi-tenancy-and-security.md) | Isolation, identity, RBAC, encryption, LGPD |
| [09 API design](docs/01-architecture/09-api-design.md) | REST conventions, async jobs, webhooks, versioning |
| [10 Frontend](docs/01-architecture/10-frontend.md) | Web app, planning grid, real-time collaboration, i18n |
| [11 Infrastructure](docs/01-architecture/11-infrastructure.md) | AWS layout, Kubernetes, environments, cost model |
| [12 Observability & reliability](docs/01-architecture/12-observability-and-reliability.md) | SLOs, telemetry, backups, disaster recovery |
| [13 Hosting substrates & sandbox](docs/01-architecture/13-hosting-substrates-and-sandbox.md) | Platform contract, environment ladder, the zero-cost `sandbox` on OCI, graduation to AWS |

### 02 · Architecture Decision Records
The [ADR index](docs/02-adr/README.md) lists every significant decision, the alternatives considered and the reasons for the choice.

### 03 · Engineering
| Document | What it answers |
|---|---|
| [Repository structure](docs/03-engineering/repository-structure.md) | Monorepo layout, module boundaries |
| [Development workflow](docs/03-engineering/development-workflow.md) | Branching, reviews, CI/CD, releases |
| [Work management](docs/03-engineering/work-management.md) | Milestones, claims, 48-hour rule, dependencies, evidence, agents |
| [AI contribution workflow](docs/03-engineering/ai-workflow.md) | How agents build Horizon: roles, risk tiers, the loop, token budget |
| [Testing strategy](docs/03-engineering/testing-strategy.md) | Test pyramid, ML evaluation gates, load tests |
| [Coding standards](docs/03-engineering/coding-standards.md) | Python, TypeScript, SQL and Go conventions |

### 04 · Operations
| Document | What it answers |
|---|---|
| [Incident response](docs/04-operations/incident-response.md) | Severity levels, on-call, communication |
| [Comparing members](docs/04-operations/members-sync.md) | The daily comparison of each tenant's members with Keycloak, its alerts, and what to do when it refuses |
| [Customer provisioning](docs/04-operations/customer-provisioning.md) | Connecting a customer's directory over SCIM, and what to do when somebody who left still has access |
| [Customer SSO](docs/04-operations/customer-sso.md) | Connecting a customer's own identity provider, what to do when a sign-in fails, and how to try a real one |
| [Audit integrity](docs/04-operations/audit-integrity.md) | What each finding of the audit check means and what to do |
| [Excel add-in](docs/04-operations/excel-add-in.md) | Installing it from an environment, what a planner sees, and what is still to be tried in a real Excel |
| [Provisioner](docs/04-operations/provisioner.md) | What creates the tenants asked for in the admin console, what it holds, and what to do when a request fails |
| [Scheduler](docs/04-operations/scheduler.md) | What starts tenants' scheduled work, what each environment needs for it, and its alerts |
| [Customer onboarding](docs/04-operations/customer-onboarding.md) | From signed contract to first published forecast |
| [Data retention](docs/04-operations/data-retention.md) | What is deleted from a tenant every week, how to see it first, and how to stop it |
| [Tenant offboarding](docs/04-operations/tenant-offboarding.md) | Closing a customer's tenant, reopening it, and when its data may be erased |
| [Data subject requests](docs/04-operations/data-subject-requests.md) | Answering a person who asks for their data, its correction or its deletion |
| [Self-hosted CI runner](docs/04-operations/self-hosted-runner.md) | Running each contributor's checks on their own PC, and the shared jobs on the admins' |

### Reference
- [Glossary](docs/glossary.md): S&OP, forecasting and platform vocabulary (EN / PT-BR).
- [Contributing](CONTRIBUTING.md) · [Security policy](SECURITY.md)

---

## Architecture at a glance

```mermaid
flowchart LR
    subgraph Customer["Customer environment"]
        ERP["ERP / WMS / CRM<br/>TOTVS · SAP · Sankhya · Omie"]
        BA["Bridge Agent<br/>(outbound-only)"]
        ERP --- BA
    end

    subgraph Horizon["Horizon (AWS sa-east-1)"]
        WEB["Web app<br/>React + TS"]
        IGW["Ingestion gateway<br/>agents only, own boundary"]
        API["Core API<br/>FastAPI modular monolith"]
        WF["Temporal<br/>workflows"]
        WK["Workers<br/>ingest · planning · inventory"]
        ML["ML compute<br/>one isolated Ray cluster per run"]
        CP["AI copilot<br/>Claude + semantic layer"]
        PG[("PostgreSQL<br/>system of record")]
        CH[("ClickHouse<br/>analytical serving")]
        S3[("S3 lake<br/>Parquet · artifacts")]
    end

    BA -- "HTTPS / mTLS" --> IGW
    IGW --> S3
    IGW --> WF
    WEB --> API
    API --> PG
    API --> CH
    API --> WF
    WF --> WK
    WF --> ML
    WK --> S3
    ML --> S3
    WK --> CH
    CP --> API
```

**Main choices:** one Python modular monolith with several deployable roles (planning, inventory and approvals stay together), plus a small ingestion gateway that is the only thing customer agents can reach; PostgreSQL as the system of record; a Parquet lake on S3 as the source of truth for facts, with ClickHouse as a serving store that can be rebuilt from it; Temporal for every long-running process; Ray for ML work spread across many machines; probabilistic forecasts chosen per series by backtesting; planner adjustments stored as an event-sourced log, which makes Forecast Value Added (FVA) measurement come almost for free. [The overview](docs/01-architecture/00-overview.md) explains each choice.

### Tech stack

| Layer | Choice |
|---|---|
| Backend | Python 3.12, FastAPI modular monolith with several deployable roles, uv |
| System of record | PostgreSQL 16 with forced row-level security per tenant |
| Analytics | ClickHouse, rebuildable from the lake |
| Lake | Parquet on S3-API object storage |
| Workflows | Temporal |
| ML compute | Ray, one isolated cluster per forecast run |
| Identity | Keycloak (OIDC) |
| Cache | Valkey (Redis protocol) |
| Frontend | React and TypeScript, pnpm workspace |
| AI copilot | Claude with a semantic layer |
| Telemetry | OpenTelemetry (OTLP) |
| Infrastructure | Kubernetes, Helm, Terraform; `sandbox` on OCI Always Free, production on AWS `sa-east-1` |

---

## Contributing

Work is tracked as GitHub issues generated from the roadmap in `.github/roadmap/`. Each issue's **Outcome** and **Acceptance criteria** are its spec.

1. **Pick.** Choose a `status:ready` issue in the earliest open milestone. Comment `/claim`: workbot assigns it to you and starts a 48-hour clock, which each `/update` comment resets. `/start` moves it to In Progress ([work management](docs/03-engineering/work-management.md)).
2. **Plan.** Post the plan on the issue. The change's **risk tier** decides what comes next ([AI workflow §3](docs/03-engineering/ai-workflow.md#3-risk-tiers)):
   - **Tier 1** (docs, tests, a fix with a failing test): build right away.
   - **Tier 2** (a new endpoint, module, migration or dependency) and **Tier 3** (infra, security, tenancy, `.github/`, `tools/`, architecture docs): wait until `plan:approved` is applied, by a maintainer or by their agent on the terms of [AGENTS.md rule 6](AGENTS.md). The `horizon/approval` check enforces it.
3. **Build.** One issue, one branch (`feat/<n>-<slug>`), one PR with `Closes #n`. For each criterion, write the failing test, then the code. Use Conventional Commits.
4. **Check.** `uv run --project backend tools/check.py --changed` checks what the branch changes and prints only what fails; without `--changed` it runs every check. CI runs the same checks plus integration tests against the local stack's services.
5. **Merge.** People merge, approve plans and apply infrastructure. When the PR merges, workbot verifies the evidence and unblocks the issues that depend on this one.

With Claude Code, `/work <n>` runs this loop and `/handoff` pauses it. The [AI contribution workflow](docs/03-engineering/ai-workflow.md) describes the roles and rules for agents. The full rules are in [CONTRIBUTING](CONTRIBUTING.md); the [documentation map](#documentation-map) above shows where the architecture and engineering docs live.

---

## License

Proprietary and confidential. © 2026 Voryxal Softworks. All rights reserved. See [LICENSE](LICENSE).
