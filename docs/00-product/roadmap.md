# Scope & Roadmap

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-10 |
| **Related** | [Vision](vision.md) · [Architecture overview](../01-architecture/00-overview.md) |

The roadmap is set by **phases with exit criteria**, not dates alone. A phase ends when its exit criteria are met. The dates assume the team in §6; they move if the team changes.

---

## 1. Module map

```mermaid
flowchart TB
    subgraph Foundation["Platform foundation"]
        T[Tenancy & identity]
        I[Integrations & data quality]
        MD[Master data & hierarchies]
        WF[Workflow & notifications]
    end

    subgraph Demand["Demand"]
        FC[Statistical / ML forecasting]
        DP[Collaborative demand planning]
        EV[Events & promotions]
        NP[New product introduction]
        DS[Demand sensing]
    end

    subgraph Supply["Inventory & supply"]
        IO[Inventory policy optimization]
        RP[Replenishment & purchase suggestions]
        DRP[Distribution requirements planning]
        RCCP[Rough-cut capacity]
        MEIO[Multi-echelon optimization]
    end

    subgraph Decide["Decide"]
        SOP[S&OP cycle workflow]
        SC[Scenarios]
        FIN[Financial projection]
        CP[AI copilot]
    end

    Foundation --> Demand --> Supply --> Decide
    Demand --> Decide
```

## 2. Phases

Each phase is split into **milestones that climb the environment ladder** (local → sandbox → AWS dev / staging → production): everything is built and proven locally first, then on the zero-cost sandbox, then on AWS. Milestones and their work items live in [`.github/roadmap/`](../../.github/roadmap/) and are synced to GitHub ([work management §2](../03-engineering/work-management.md#2-milestones-and-work-items)).

| Phase | Milestones (due) |
|---|---|
| 0. Foundations | M0.1 Local foundation (2027-01-08) → M0.2 Data foundation (01-29) → **M0.3 First local forecast** (02-19) → M0.4 Core platform (03-05) → M0.5 App shell and first screens (03-19) → **M0.6 Sandbox foundation** (04-02, phase exit) |
| 1. Trusted Forecast | M1.0 Cloud foundation, AWS dev and staging (04-16) → M1.1 Forecasting engine v1 (05-28) · M1.2 Integrations v1 (06-04) · M1.3 Planning v1 (06-11) · M1.4 Inventory v1 (06-25) · M1.5 Customer platform (06-25) → M1.6 Production foundation (07-09) → **M1.7 Design-partner launch** (08-02, phase exit) |
| 2. Plan Together | M2.1 Forecasting v2 (10-08) · M2.2 Supply v2 (10-29) · M2.3 S&OP and scenarios (11-26) · M2.4 Integrations v2 (12-10) · M2.5 Copilot v1 (12-17) → **M2.6 Go-to-market** (2028-02-07, phase exit) |
| 3. Scale & Sense | M3.1 Demand sensing and capacity (2028-05-05) · M3.2 Multi-echelon optimisation (06-30) · M3.3 Copilot channels and Excel (07-28) · M3.4 Finance and collaboration (09-08) · M3.5 Enterprise and scale (11-10) → **M3.6 Certifications** (12-27, phase exit) |

Real customer data never enters `local` or `sandbox`; design-partner data first reaches `staging` in M1.0 through the approved anonymisation pipeline.

### Phase 0: Foundations (months 0 to 3)

**Goal:** a first useful forecast, early, then the platform skeleton that every module builds on.

The first useful forecast comes before the platform polish: by M0.3 a planner can upload synthetic ERP-style history, get a reproducible forecast evaluated on an untouched holdout, review it on one screen and export it, all locally. Identity, the serving store and the sandbox follow and answer needs that workflow exposes (a batch missing its deadline, a query missing its latency target, an export needing a stronger contract).

- Monorepo, local stack (Docker Compose), CI/CD, infrastructure as code. Everything runs locally first; the zero-cost `sandbox` comes next, then dev / staging / production on AWS in Phase 1 or when a [graduation trigger](../01-architecture/13-hosting-substrates-and-sandbox.md#7-graduation-from-sandbox-to-aws) fires.
- Tenancy, Keycloak identity, RBAC, audit log.
- Canonical data model with a declared grain, file upload (CSV / XLSX), data quality checks, versioned demand snapshots.
- First forecast: seasonal naive and two challengers, rolling-origin backtest with an untouched holdout, reproducible runs, review screen and export.
- Lake (S3 / Parquet), Temporal workflows, then ClickHouse projections.
- Design system and app shell.

**Exit criteria:** on the sandbox, an internal user can create a tenant, upload the synthetic dataset, see validated data and an evaluated forecast in the UI, export it, and every step is traced and audited.

### Phase 1: MVP, "Trusted Forecast" (months 2 to 7)

**Goal:** a design partner replaces their spreadsheet forecast and inventory targets with Horizon.

| Area | Scope |
|---|---|
| Forecasting | Demand classification; model zoo (naive family, ETS, ARIMA, Theta, Croston / TSB / ADIDA, LightGBM global, Chronos-class zero-shot); rolling-origin backtesting; per-series champion selection; quantile forecasts; Brazilian holiday calendar; outlier and stockout cleansing |
| Planning | Plan versions; hierarchical grid (product / location / customer / channel); adjustments with disaggregation; locks; comments; demand review stage; publish & freeze; FVA |
| Inventory | Service-level-driven safety stock and reorder point; ABC/XYZ; inventory health dashboard |
| Integrations | File upload; generic SQL connector through the Bridge Agent; TOTVS Protheus; SAP Business One; public REST API v1; export to CSV / XLSX / Parquet |
| Platform | SSO (OIDC / SAML), PT-BR + EN UI, usage metering, admin console |

**Exit criteria:**
- 3 design partners live, each with ≥ 2 published cycles.
- Backtested WAPE beats seasonal naive on ≥ 80 % of revenue-weighted series for every partner.
- Weekly forecast run for 100 k series completes in < 60 min at p95.
- Grid p95 < 300 ms on a 200 k-series tenant **while** a 100 k-series forecast run loads and other tenants ingest and export (the mixed-load benchmark in [data platform §4.5](../01-architecture/02-data-platform.md#45-workload-isolation)). The first production cell is sized from this test.
- No P1 security finding open from the external penetration test.

### Phase 2: "Plan Together" (months 7 to 13)

| Area | Scope |
|---|---|
| Forecasting | Hierarchical reconciliation (MinT-shrink, bottom-up, top-down); price and promotion drivers; weather drivers; new-product forecasting by similarity (attribute embeddings); model explanations |
| Planning | Full S&OP cycle (demand → supply → pre-S&OP → executive) with stages, deadlines and tasks; scenarios; financial projection (revenue, margin, inventory value); gap-to-budget |
| Inventory | Replenishment and purchase suggestions (MOQ, lot multiples, lead-time variability); DRP across DCs; policy simulation |
| Copilot | Web copilot: question answering on the semantic layer, forecast explanations, cycle summary and draft executive deck |
| Integrations | SAP S/4HANA, Sankhya, Omie, TOTVS RM / Datasul; webhooks; SCIM |
| Go-to-market | Self-serve trial with sample data; ES-419 UI; billing integration |

**Exit criteria:** 15 paying customers; ≥ 50 % of them run the S&OP workflow in the product; GRR tracking ≥ 90 %.

### Phase 3: "Scale & Sense" (months 13 to 24)

- Demand sensing (daily, using order-book and POS signals).
- Multi-echelon inventory optimization.
- Rough-cut capacity planning (resource / line level, not detailed scheduling).
- Copilot in Microsoft Teams, WhatsApp Business and email; scheduled agent routines.
- Excel add-in (read / write to plan versions).
- Budget reconciliation for finance.
- CPFR / supplier collaboration portal.
- Optional dedicated ("silo") deployment for enterprise customers; second region (us-east-1).
- SOC 2 Type II and ISO 27001 certifications.

## 3. MVP definition: in and out

| In the MVP | Not in the MVP |
|---|---|
| Weekly and monthly buckets | Daily buckets (Phase 3 demand sensing) |
| Up to 4 hierarchies with up to 8 levels each | Unlimited user-defined dimensions |
| Single-echelon inventory policies | Multi-echelon |
| Calendar and promotion drivers | Price elasticity, weather |
| Demand review stage | Full five-stage S&OP |
| Web UI | Teams / WhatsApp / Excel add-in |
| Pooled multi-tenancy | Dedicated deployments |

## 4. Design-partner programme

- **3 to 5 design partners** recruited before Phase 1 starts: ICP companies with a cooperative data team, on two different ERPs (at least one TOTVS Protheus).
- Discounted pricing in return for weekly feedback sessions, anonymised accuracy data for benchmarks, and a reference case at the end.
- Every partner gets a **baseline study** in week 2: their historical forecast (if any) against Horizon's backtest. This becomes the case study.

## 5. Dependencies and critical path

```mermaid
gantt
    dateFormat  YYYY-MM-DD
    title Milestones (indicative)
    section Phase 0
    M0.1 Local foundation           :m01, 2026-12-14, 2027-01-08
    M0.2 Data foundation            :m02, after m01, 2027-01-29
    M0.3 First local forecast       :m03, after m02, 2027-02-19
    M0.4 Core platform              :m04, after m03, 2027-03-05
    M0.5 App shell                  :m05, after m04, 2027-03-19
    M0.6 Sandbox foundation         :m06, after m05, 2027-04-02
    section Phase 1
    M1.0 Cloud foundation           :m10, after m06, 2027-04-16
    M1.1 Forecasting engine v1      :m11, after m10, 2027-05-28
    M1.2 Integrations v1            :m12, after m10, 2027-06-04
    M1.3 Planning v1                :m13, after m10, 2027-06-11
    M1.4 Inventory v1               :m14, after m11, 2027-06-25
    M1.5 Customer platform          :m15, after m10, 2027-06-25
    M1.6 Production foundation      :m16, 2027-05-03, 2027-07-09
    M1.7 Design-partner launch      :m17, after m16, 2027-08-02
    section Phase 2
    M2.1 Forecasting v2             :m21, after m17, 2027-10-08
    M2.2 Supply v2                  :m22, after m17, 2027-10-29
    M2.3 S&OP and scenarios         :m23, after m17, 2027-11-26
    M2.4 Integrations v2            :m24, 2027-10-11, 2027-12-10
    M2.5 Copilot v1                 :m25, 2027-10-11, 2027-12-17
    M2.6 Go-to-market               :m26, 2027-11-29, 2028-02-07
```

## 6. Team assumptions

| Phase | Team | Notes |
|---|---|---|
| Phase 0 to 1 | 1 tech lead / architect, 2 backend (Python), 1 frontend (TypeScript), 1 ML engineer / data scientist, 1 product designer (part-time), 1 product manager / founder | 6 to 7 people |
| Phase 2 | + 1 backend, + 1 frontend, + 1 ML, + 1 integrations engineer, + 1 customer success / solutions | 11 to 12 people |
| Phase 3 | + SRE / platform, + security / compliance, + 2 engineers | ~16 people |

The architecture is designed for a team of this size: **one deployable codebase with a few process roles**, managed services where they save operations work, and no microservice sprawl. See [ADR-0002](../02-adr/0002-modular-monolith.md).
