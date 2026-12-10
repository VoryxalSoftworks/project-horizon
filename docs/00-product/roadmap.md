# Scope & Roadmap

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-09 |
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

### Phase 0: Foundations (months 0 to 2)

**Goal:** the platform skeleton that every module builds on.

- Monorepo, CI/CD, infrastructure as code. A zero-cost `sandbox` environment comes first, then dev / staging / production on AWS when a [graduation trigger](../01-architecture/13-hosting-substrates-and-sandbox.md#7-graduation-from-sandbox-to-aws) fires.
- Tenancy, Keycloak identity, RBAC, audit log.
- Canonical data model, file upload (CSV / XLSX), data quality checks.
- Lake (S3 / Parquet), ClickHouse serving store, Temporal workflows.
- Design system and app shell.

**Exit criteria:** an internal user can create a tenant, upload a sample dataset, see validated data in the UI, and every step is traced and audited.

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
    title Critical path (indicative)
    section Phase 0
    Platform skeleton & IaC        :p0a, 2027-01-04, 45d
    Data model & ingestion          :p0b, 2027-01-18, 45d
    section Phase 1
    Forecasting engine v1           :p1a, after p0b, 90d
    Planning grid & adjustments     :p1b, after p0a, 110d
    Protheus + SAP B1 connectors    :p1c, after p0b, 75d
    Inventory policies              :p1d, after p1a, 40d
    Design partner rollout          :p1e, after p1c, 60d
    section Phase 2
    Reconciliation & drivers        :p2a, after p1a, 90d
    S&OP workflow & scenarios       :p2b, after p1b, 120d
    Copilot v1                      :p2c, after p1e, 90d
```

## 6. Team assumptions

| Phase | Team | Notes |
|---|---|---|
| Phase 0 to 1 | 1 tech lead / architect, 2 backend (Python), 1 frontend (TypeScript), 1 ML engineer / data scientist, 1 product designer (part-time), 1 product manager / founder | 6 to 7 people |
| Phase 2 | + 1 backend, + 1 frontend, + 1 ML, + 1 integrations engineer, + 1 customer success / solutions | 11 to 12 people |
| Phase 3 | + SRE / platform, + security / compliance, + 2 engineers | ~16 people |

The architecture is designed for a team of this size: **one deployable codebase with a few process roles**, managed services where they save operations work, and no microservice sprawl. See [ADR-0002](../02-adr/0002-modular-monolith.md).
