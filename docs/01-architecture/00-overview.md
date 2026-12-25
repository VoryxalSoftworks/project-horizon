# 00 · Architecture Overview

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-10 |
| **Audience** | Every engineer; technical buyers (sanitised version) |

This document describes the whole system on one page and links to the deep dives. If something here conflicts with a deep-dive document, the deep dive is more specific. Fix whichever one is wrong.

---

## 1. Architectural drivers

### 1.1 Quality attributes, in priority order

| # | Attribute | What it means for Horizon | Target |
|---|---|---|---|
| 1 | **Tenant isolation & data protection** | A customer's sales data is commercially sensitive. A cross-tenant leak would end the company. | Zero cross-tenant reads; enforced in two independent layers |
| 2 | **Correctness & traceability** | Every number can be traced to its inputs, model version and edits | 100 % of plan values have lineage |
| 3 | **Interactive performance** | Planners work in a grid over hundreds of thousands of series | Grid read p95 < 300 ms; adjustment applied p95 < 3 s for scopes up to 50 k leaves |
| 4 | **Batch throughput & cost** | Weekly forecasts over millions of series must be fast and cheap | 100 k series end to end in < 60 min; compute < 2 % of revenue |
| 5 | **Evolvability** | A small team must ship fast for years | One codebase, clear module boundaries, few moving parts |
| 6 | **Availability** | Planning is weekly / monthly, not real-time trading | 99.9 % monthly for the web app and API |

### 1.2 Constraints

- **Team size:** 6 to 16 engineers over the first 24 months ([roadmap §6](../00-product/roadmap.md#6-team-assumptions)). This rules out a microservices architecture.
- **Data residency:** Brazilian customers expect data stored in Brazil (LGPD, contractual requirement in many deals). Primary region **AWS sa-east-1 (São Paulo)**.
- **Customer ERPs are often on-premise**, behind firewalls that do not allow inbound connections.
- **Budget:** infrastructure baseline must stay under about US$ 6 k / month until ~20 customers ([infrastructure §7](11-infrastructure.md#7-cost-model)).

### 1.3 Architectural principles

1. **Modular monolith, multiple runtime roles.** One Python codebase with strict internal module boundaries, deployed as several process types (API, workers, ML workers). We split out a service only when a module needs a different scaling profile *and* a different release cadence. ([ADR-0002](../02-adr/0002-modular-monolith.md))
2. **Postgres is the system of record for state; the lake is the system of record for facts.** ClickHouse and every cache can be rebuilt from those two. ([ADR-0004](../02-adr/0004-postgresql-system-of-record.md), [ADR-0005](../02-adr/0005-clickhouse-and-parquet-lake.md))
3. **Immutable data, versioned outputs.** Ingestion batches, forecast runs and published plans are immutable and identified by IDs. Corrections create new versions; they never overwrite.
4. **Everything long-running is a durable workflow.** Ingestion, forecasting, publishing and copilot routines run in Temporal, with retries, timeouts and visibility. No hand-built job tables, no cron scripts. ([ADR-0006](../02-adr/0006-temporal-workflows.md))
5. **Tenant context is explicit, mandatory and minted in few places.** No query, job, file or log line exists without a `tenant_id`. The context is created only from verified credentials (access token, agent certificate, signed workflow grant), and every downstream credential is tenant-bound, so a mistake fails closed. ([ADR-0016](../02-adr/0016-tenant-context-and-least-privilege-credentials.md))
6. **Managed services for undifferentiated heavy lifting.** We run what makes us different (forecasting, planning) and buy the rest (databases, workflow engine, LLMs).
7. **Design for the median customer, scale for the 95th percentile.** The median tenant has ~20 k series; the architecture must handle 2 M without redesign.

## 2. System context

```mermaid
flowchart TB
    subgraph Users
        P["Planners & S&OP team<br/>(browser)"]
        X["Executives<br/>(browser, email, Teams)"]
        A["Tenant admins & IT"]
    end

    subgraph External["External systems"]
        ERP["Customer ERP / WMS / CRM<br/>(on-prem or cloud)"]
        BI["Customer BI<br/>Power BI, Looker"]
        IDP["Customer IdP<br/>Entra ID, Google, Okta"]
        LLM["LLM provider<br/>Anthropic Claude"]
        WX["Weather & macro data"]
        BILL["Billing / NFS-e provider"]
        MSG["Email, Teams, WhatsApp"]
    end

    H(("Horizon<br/>platform"))

    P --> H
    X --> H
    A --> H
    ERP -- "Bridge Agent / API / files" --> H
    H -- "exports, API, webhooks" --> BI
    IDP -- "SAML / OIDC / SCIM" --> H
    H -- "prompts (no raw bulk data)" --> LLM
    WX --> H
    H --> BILL
    H --> MSG
```

## 3. Containers

```mermaid
flowchart TB
    subgraph Edge
        CF["CloudFront + WAF"]
        ALB["Application Load Balancer"]
        ILB["Agent load balancer<br/>(mTLS, separate hostname)"]
    end

    subgraph Gateway["EKS: ingest namespace (own network boundary)"]
        IGW["ingest-gateway<br/>agent enrolment, job plans,<br/>upload hand-off"]
    end

    subgraph App["EKS cluster: application"]
        WEB["web<br/>React SPA (static on S3/CloudFront)"]
        API["api<br/>FastAPI · REST + WebSocket"]
        WRK["worker<br/>Temporal activities: ingest,<br/>planning, inventory, exports"]
        CPL["copilot<br/>LLM orchestration"]
        KC["Keycloak<br/>identity"]
    end

    subgraph Compute["EKS cluster: ML node pools (spot)"]
        RAY["Ray clusters (KubeRay)<br/>one per run, one tenant each:<br/>forecasting, backtesting, optimization"]
    end

    subgraph Data["Managed data services"]
        PG[("Aurora PostgreSQL<br/>state, plans, adjustments,<br/>workflow metadata")]
        CH[("ClickHouse<br/>facts, forecasts,<br/>plan cells, aggregates")]
        RD[("ElastiCache Redis<br/>cache, pub/sub, rate limits")]
        S3[("S3<br/>raw / curated lake,<br/>model artifacts, exports")]
        TMP["Temporal Cloud<br/>workflow engine"]
    end

    BA["Bridge Agent (Go)<br/>customer premises"]

    CF --> WEB
    CF --> ALB --> API
    ALB --> KC
    BA -- "mTLS, outbound only" --> ILB --> IGW
    IGW -- "agent tables only" --> PG
    IGW -- "pre-signed raw/ uploads" --> S3
    IGW -- "start ingestion workflows" --> TMP
    API --> PG & CH & RD & S3 & TMP
    CPL --> API
    TMP <--> WRK
    TMP <--> RAY
    WRK --> PG & CH & S3
    RAY -- "run prefix only" --> S3
```

ML jobs never touch the databases: they read inputs from and write outputs to S3, and a `worker` activity loads the outputs into ClickHouse and records run metadata in PostgreSQL.

| Container | Technology | Responsibility | Scales on |
|---|---|---|---|
| `web` | React 19, TypeScript, Vite, TanStack Query, TanStack Virtual, ECharts | Every user interface | CDN |
| `api` | Python 3.13, FastAPI, SQLAlchemy 2, Pydantic v2 | Synchronous requests, authorization, grid queries, WebSocket fan-out | CPU, request rate |
| `worker` | Same codebase, Temporal Python SDK | Ingestion, validation, adjustment propagation, inventory policy computation, exports | Temporal task-queue backlog |
| `ml` (Ray) | Same codebase, Ray 2.x, statsforecast, mlforecast, LightGBM, PyTorch | Feature building, training, backtesting, forecasting, reconciliation | Number of series in queued runs |
| `copilot` | Same codebase, Anthropic SDK | LLM conversations, tool calls on the semantic layer | Concurrent conversations |
| `ingest-gateway` | Separate small Python service in the monorepo (own image, imports only `core` and the ingestion contracts) | The only endpoint Bridge Agents talk to: enrolment, mTLS authentication, signed job plans, heartbeats, upload hand-off to S3, starting ingestion workflows | Connected agents, upload rate |
| Keycloak | Keycloak 26 | Login, SSO federation, MFA, tokens | Rarely |
| Bridge Agent | Go, single static binary (Windows / Linux) | Pull data from on-premise databases and push it to Horizon | Per customer |

See [ADR-0003](../02-adr/0003-python-backend-typescript-frontend.md) for the language choices.

## 4. Modules inside the monolith

Modules follow the bounded contexts in the [domain model](01-domain-model.md). The rules:

- A module exposes a **public interface** (`<module>/api.py`: service functions and DTOs). Other modules import only that file. An import-linter contract in CI enforces this.
- A module **owns its tables**. Another module never reads them directly, even though they sit in the same database.
- Modules communicate **synchronously** through public interfaces, or **asynchronously** through domain events written to an outbox table and dispatched by a worker.

| Module | Owns | Examples of what it does |
|---|---|---|
| `tenancy` | tenants, subscriptions, entitlements, feature flags | Create a tenant, check a limit |
| `identity` | users, groups, roles, permissions, API keys | Authorize an action on a scope |
| `catalog` | items, locations, customers, channels, attributes, hierarchies | Master data CRUD, hierarchy versions |
| `ingestion` | connectors, sync schedules, batches, data quality reports | Run a sync, validate a batch |
| `forecasting` | forecast configs, runs, model registry, accuracy | Start a run, read backtest results |
| `planning` | plan versions, adjustments, locks, comments, snapshots | Apply an adjustment, publish a plan |
| `sop` | cycles, stages, tasks, decisions, meeting notes | Move a cycle to the next stage |
| `inventory` | policies, parameters, recommendations | Compute safety stock, propose orders |
| `scenarios` | scenarios, assumptions, comparisons | Fork a plan, compare scenarios |
| `copilot` | conversations, tool-call logs, routines | Answer a question |
| `notifications` | notices, deliveries, preferences | Mail that a forecast run ended |
| `billing` | usage meters, invoices pushed | Daily active-series snapshot |
| `audit` | append-only audit log | Record every security-relevant action |

## 5. Key flows

### 5.1 Weekly forecasting cycle (batch)

```mermaid
sequenceDiagram
    autonumber
    participant SCH as Temporal schedule
    participant ING as worker: ingestion
    participant S3 as S3 lake
    participant DQ as worker: data quality
    participant ML as Ray cluster for this run
    participant LD as worker: load
    participant CH as ClickHouse
    participant PG as PostgreSQL
    participant UI as Planner (web)

    SCH->>ING: SyncWorkflow(tenant)
    ING->>S3: write raw batch (Parquet, immutable)
    ING->>DQ: validate & conform
    DQ->>S3: curated tables (new snapshot)
    DQ->>CH: load facts for serving
    DQ->>PG: batch status + DQ report
    SCH->>ML: ForecastRunWorkflow(tenant, snapshot): new isolated cluster, run-scoped credentials
    ML->>S3: read curated snapshot
    ML->>ML: classify → cleanse → backtest → select → forecast → reconcile
    ML->>S3: model artifacts, run outputs (run prefix only)
    Note over ML: cluster and namespace deleted
    LD->>S3: read run outputs
    LD->>CH: forecast quantiles (run_id), batch workload class
    LD->>PG: run metadata, accuracy summary
    PG-->>UI: "New statistical forecast ready" (notification)
    UI->>PG: create plan version from run_id
```

### 5.2 Planner adjustment (interactive)

```mermaid
sequenceDiagram
    autonumber
    participant UI as Grid (web)
    participant API as api
    participant PG as PostgreSQL
    participant WRK as worker: planning
    participant CH as ClickHouse
    participant RD as Redis pub/sub

    UI->>API: POST /plan-versions/{id}/adjustments<br/>{scope, periods, op: set_total=12000, method: proportional, base_seq}
    API->>API: authorize scope (RBAC + locks)
    API->>PG: check no cell in scope changed after base_seq (else 409 + current values),<br/>insert adjustment (append-only), status=pending
    API-->>UI: 202 + adjustment_id (optimistic UI shows new total)
    API->>WRK: start PropagateAdjustment (Temporal)
    WRK->>CH: read leaf base values in scope
    WRK->>WRK: disaggregate respecting locks
    WRK->>CH: insert new leaf cell versions
    WRK->>PG: status=applied, leaf_count, delta
    WRK->>RD: publish plan_version.updated
    RD-->>UI: WebSocket event → refetch visible cells
```

Small scopes (≤ 2,000 leaves) skip Temporal and are applied inside the API request so they feel instant. Larger scopes run as a workflow. The UI does not need to know which path was taken. See [planning engine §5](05-planning-engine.md#5-adjustment-engine).

## 6. Data stores and ownership

| Store | Holds | Source of truth? | Backup / recovery |
|---|---|---|---|
| Aurora PostgreSQL | Tenants, users, master data, configs, plan versions, **adjustment log**, workflow state of the S&OP process, audit | **Yes**, for all state | PITR 35 days, cross-region snapshot copy |
| S3 lake | Raw ingests, curated snapshots, forecast run outputs, model artifacts | **Yes**, for facts and ML outputs | Versioning + Object Lock on raw zone; cross-region replication |
| ClickHouse | Serving copies of facts, forecasts, materialised plan cells, roll-ups | **No**, rebuildable from PG + S3 | Backups for faster recovery; can be rebuilt fully |
| Redis | Cache, pub/sub, rate limits, sessions of the copilot | No | None needed |
| Temporal Cloud | Workflow histories | For in-flight execution only | Managed |

## 7. Cross-cutting concerns

| Concern | Approach | Document |
|---|---|---|
| Multi-tenancy | Pooled, `tenant_id` everywhere, Postgres RLS, ClickHouse row policies + query layer, per-tenant S3 prefixes and KMS keys | [08](08-multi-tenancy-and-security.md) |
| Identity | Keycloak (OIDC); customer SSO federation; API keys for machines | [08](08-multi-tenancy-and-security.md) |
| Authorization | RBAC + data scopes (for example "Sales Southeast can edit channel=Retail, region=SE") | [08](08-multi-tenancy-and-security.md) |
| Observability | OpenTelemetry everywhere; Grafana stack; Sentry | [12](12-observability-and-reliability.md) |
| Configuration | Typed settings (Pydantic), per-tenant config in Postgres, feature flags | [03-engineering](../03-engineering/coding-standards.md) |
| Internationalisation | ICU messages; PT-BR, EN, ES-419; per-tenant currency and fiscal calendar | [10](10-frontend.md) |
| API | REST + JSON, OpenAPI 3.1 as contract, async job pattern, webhooks | [09](09-api-design.md) |

## 8. Scale envelope

Sizing assumptions used throughout the documents:

| Dimension | Median tenant | Large tenant (p95) | Design limit per tenant |
|---|---|---|---|
| Active series (forecast level) | 20 k | 300 k | 2 M |
| History length | 3 years weekly (156 periods) | 5 years weekly | 10 years |
| Forecast horizon | 52 weeks / 18 months | 104 weeks | 156 weeks |
| Quantiles stored | 5 (p10, p25, p50, p75, p90) | 9 | 19 |
| Fact rows (history) | ~3 M | ~80 M | ~1 B |
| Forecast rows per run (× quantiles) | ~5 M | ~140 M | ~1.5 B |
| Concurrent planners | 5 | 40 | 200 |

At 100 tenants with this mix, ClickHouse holds a few billion rows: comfortably inside a 3-node cluster thanks to columnar compression (typically 10 to 20 times for this kind of data).

## 9. What we explicitly avoided

| Rejected option | Why |
|---|---|
| Microservices from day one | Operations overhead and distributed-transaction complexity a 6-person team cannot afford |
| Kafka as the backbone | Our flows are batch and workflow-shaped; Temporal + an outbox covers it. We will revisit for Phase 3 demand sensing if streaming volume justifies it. |
| A single Postgres for everything, including time series | Fine for the first tenant, but grid roll-ups over 100 M+ rows become the bottleneck within the first year |
| Building our own in-memory OLAP cube | Huge effort; ClickHouse + materialised plan cells gives us ~90 % of the benefit |
| Per-tenant databases by default | Operations cost grows with every customer; we keep a silo option for enterprise in Phase 3 |
| Spark | Ray + Polars / DuckDB fits our Python ML stack better at our data sizes, with lower overhead |
