# 01 · Domain Model

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-27 |
| **Related** | [Data platform](02-data-platform.md) · [Planning engine](05-planning-engine.md) · [Glossary](../glossary.md) |

---

## 1. Bounded contexts

```mermaid
flowchart LR
    subgraph Core["Core domain (where we differentiate)"]
        FC["Forecasting"]
        PL["Planning"]
        INV["Inventory"]
        SOP["S&OP process"]
    end
    subgraph Supporting
        CAT["Catalog<br/>(master data & hierarchies)"]
        ING["Ingestion & data quality"]
        SC["Scenarios"]
        CP["Copilot"]
    end
    subgraph Generic
        TEN["Tenancy & billing"]
        IDN["Identity & access"]
        NTF["Notifications"]
        AUD["Audit"]
    end

    ING -->|"curated facts"| FC
    CAT -->|"hierarchies, attributes"| FC
    CAT --> PL
    FC -->|"forecast run"| PL
    PL -->|"published plan"| INV
    PL --> SOP
    INV --> SOP
    SC --> PL
    CP -.->|"reads via semantic layer"| PL & FC & INV
```

**Core domain** is where we spend most of our design effort and senior engineering time. **Generic** contexts use well-known patterns or bought components.

## 2. Canonical data model

Every source system is mapped into one **canonical model**. Connectors are responsible for that mapping. Everything after ingestion speaks only canonical. Its datasets, columns, grain rules and versions are in [canonical contracts](../03-engineering/canonical-contracts.md), defined in code by `horizon.core.canonical`.

### 2.1 Master data

| Entity | Key fields | Notes |
|---|---|---|
| `Item` | `item_code`, description, UoM, attributes (JSON), lifecycle status, launch / end dates, unit cost, unit price | SKU. Attributes drive hierarchies and new-product similarity. |
| `Location` | `location_code`, type (plant, DC, store, virtual), region, state (UF), IBGE municipality code, attributes | Where demand is fulfilled or stock is held. State and municipality give its holidays |
| `Customer` | `customer_code`, name, segment, region, attributes | Optional; many tenants forecast without customer |
| `Channel` | `channel_code`, name | Retail, wholesale, e-commerce, export… |
| `Supplier` | `supplier_code`, name, default lead time | For replenishment |
| `ItemLocation` | item, location, sourcing (supplier / transfer source), lead time, MOQ, lot multiple, review period, shelf life | Planning parameters. Built: lead time, its standard deviation and review period ([#454](https://github.com/VoryxalSoftworks/project-horizon/issues/454)), MOQ and lot multiple ([#46](https://github.com/VoryxalSoftworks/project-horizon/issues/46)), the source where it is not the supply network's ([#127](https://github.com/VoryxalSoftworks/project-horizon/issues/127)) |
| `SupplyNetwork` | version, and for each location its source, limits and whether it sells directly | Which location supplies which (`inventory.supply_networks`, [#127](https://github.com/VoryxalSoftworks/project-horizon/issues/127)). Immutable versions, at most 5 levels |
| `UnitConversion` | item, from UoM, to UoM, factor | Units, boxes, pallets, kg, BRL |
| `Calendar` | period definitions: ISO week, month, retail 4-4-5, fiscal | Per tenant |
| `Event` | kind (holiday, promotion, campaign, closure, other), name, first and last day, locations (none: all) | A tenant's own events (`forecasting.events`). Brazilian national, state and municipal holidays are provided by the calendar ([forecasting engine §5.1](04-forecasting-engine.md#51-features-for-global-models)) |

### 2.2 Facts (time series)

| Fact | Grain | Measures | Notes |
|---|---|---|---|
| `DemandHistory` | date × item × location × [customer] × [channel] × demand_type | quantity, value, cost | `demand_type` ∈ {order, shipment, invoice, POS}. The tenant chooses which one is "demand". Orders are preferred because they are less censored by stockouts. Two types are never added: a request to a plan with several names one ([#427](https://github.com/VoryxalSoftworks/project-horizon/issues/427)). No setting holds the tenant's choice yet. |
| `InventorySnapshot` | date × item × location | on hand, in transit, on order, allocated, blocked | Used for stockout detection and inventory policies |
| `OpenSupply` | item × location × due date × document | quantity, type (PO, transfer, production order) | Replenishment input |
| `OpenOrders` | item × location × customer × due date | quantity | Order book for short-term sensing |
| `Price` | date range × item × [customer / channel] | list price, net price | Driver for elasticity (Phase 2) |
| `Promotion` | date range × item scope × customer / channel scope | mechanism, discount, display flag | Driver and event |
| `ExternalSeries` | date × series code | value | Weather, macro indicators, market data |

### 2.3 Planning objects

| Entity | Description |
|---|---|
| `ForecastConfig` | Forecast level, bucket, horizon, model zoo settings, drivers, quantiles |
| `ForecastRun` | One immutable execution of a config over a data snapshot. Holds status, timings, data snapshot ID, code version, accuracy summary |
| `SeriesModelSelection` | Per run and series: demand class, chosen models and their weights, backtest scores of all candidates, flags |
| `PlanVersion` | A working or published plan for a cycle. Linked to a base `ForecastRun`. Statuses: draft → in review → published → frozen or superseded → archived ([planning engine §2](05-planning-engine.md#2-plan-version-lifecycle)) |
| `DemandReview` | Who has to sign a draft off, until when, and who did: the last sign-off sends it to review ([planning engine §2.1](05-planning-engine.md#21-demand-review)) |
| `Adjustment` | One planner action on a scope of the plan: an **append-only** event |
| `Lock` | A cell scope that no edit changes until it is unlocked: an event of the same log as the adjustments ([planning engine §5.6](05-planning-engine.md#56-locks)) |
| `Comment` | A comment on cells of a plan version or on an event of its log, with replies ([planning engine §5.7](05-planning-engine.md#57-comments)) |
| `Snapshot` | Frozen copy of a published plan, used for accuracy measurement at lag |
| `Scenario` | A fork of a plan version with assumption overrides |
| `InventoryPolicy` | Policy type and parameters per item-location (service target, review period, safety stock method) |
| `Recommendation` | Generated suggestion: purchase order, transfer, policy change; with status (proposed → accepted / rejected / expired; accepted → exported). Built: purchases ([#46](https://github.com/VoryxalSoftworks/project-horizon/issues/46)) and transfers ([#127](https://github.com/VoryxalSoftworks/project-horizon/issues/127)) |
| `Supplier`, `SupplierPerson` | Whom the tenant sends forecasts to, and who reads them there: somebody from outside, never a member ([security §2.4](08-multi-tenancy-and-security.md#24-people-of-suppliers)) |
| `SupplierShare`, `SupplierCopy` | What a supplier gets of a plan, and one copy of it as it was sent: immutable, with the version it was made of |
| `SopCycle`, `SopStage`, `Task` | The S&OP cycle of a scope and month, its five stages with their owners and deadlines, and what is to be done in each ([planning engine §7](05-planning-engine.md#7-sop-cycle)) |
| `Decision` | A decision of the S&OP process. Not built yet |

## 3. Entity relationships (core)

```mermaid
erDiagram
    TENANT ||--o{ ITEM : owns
    TENANT ||--o{ LOCATION : owns
    TENANT ||--o{ HIERARCHY : defines
    HIERARCHY ||--o{ HIERARCHY_LEVEL : has
    HIERARCHY_VERSION ||--o{ HIERARCHY_NODE : contains
    HIERARCHY ||--o{ HIERARCHY_VERSION : versioned_as
    ITEM ||--o{ ITEM_LOCATION : stocked_at
    LOCATION ||--o{ ITEM_LOCATION : stocks

    TENANT ||--o{ FORECAST_CONFIG : configures
    FORECAST_CONFIG ||--o{ FORECAST_RUN : executes
    DATA_SNAPSHOT ||--o{ FORECAST_RUN : feeds
    FORECAST_RUN ||--o{ SERIES_MODEL_SELECTION : selects

    SOP_CYCLE ||--o{ PLAN_VERSION : produces
    FORECAST_RUN ||--o{ PLAN_VERSION : bases
    PLAN_VERSION ||--o{ ADJUSTMENT : records
    PLAN_VERSION ||--o{ LOCK : has
    PLAN_VERSION ||--o{ COMMENT : has
    PLAN_VERSION ||--o{ SNAPSHOT : frozen_as
    PLAN_VERSION ||--o{ SCENARIO : forks_into

    PLAN_VERSION ||--o{ RECOMMENDATION : drives
    ITEM_LOCATION ||--o{ INVENTORY_POLICY : governed_by
    SOP_CYCLE ||--o{ SOP_STAGE : moves_through
    SOP_STAGE ||--o{ TASK : contains
    SOP_CYCLE ||--o{ DECISION : records
```

## 4. Series identity and dimensions

A **series** is identified by the tuple of keys at the tenant's *forecast level*. The system assigns it a stable 64-bit `series_id`:

```
series_id = xxhash64(tenant_id || forecast_level_id || item_code || location_code || customer_code || channel_code)
```

- The hash is stable across runs, so accuracy history and adjustments follow a series over time.
- In ClickHouse every row of a series carries its keys. The members of each hierarchy version are a table of their own (`hierarchy_members`, [data platform §4.3](02-data-platform.md#43-grid-query-pattern)), since each hierarchy has versions of its own.
- Changes to keys (for example an item code is replaced) are handled by **series succession**: a mapping `old_series_id → new_series_id` with a start date. Forecasting concatenates histories; planning shows the successor.

### 4.1 Grain and observation states

Every demand dataset declares its **grain**: the keys and time bucket of one row (for example item × location × week). Uploads are validated against it; a row that doesn't match, or a duplicate at the grain, is a blocking data quality error. Forecast runs and demand snapshots record the grain they used.

Each series-period is in exactly one state, and the states are never collapsed into zero:

| State | Meaning | Treatment |
|---|---|---|
| `observed` | A recorded quantity, including a **recorded zero** (the source says nothing was sold) | Used as is |
| `missing` | No row for the period (outside the item's active range, a gap in the extract, or not yet loaded) | Not a zero. Excluded from the training loss and from accuracy; long gaps are flagged by data quality |
| `censored` | A recorded quantity constrained by a stockout ([forecasting §4](04-forecasting-engine.md#4-cleansing)) | Kept as recorded; the training target is imputed or excluded |

Treating a missing period as a zero drags forecasts down; treating a stockout as true demand teaches the model to under-forecast. Both mistakes are common in ERP extracts, so the upload contract carries the state explicitly.

## 5. Hierarchies

- A tenant defines up to 4 hierarchies in the MVP (product, location, customer, channel), each with up to 8 levels. Levels are taken from master data attributes (for example product: SKU → brand → category → business unit).
- Hierarchies are **versioned**. A re-classification (an SKU moves category) creates a new `HierarchyVersion`. Plan versions pin the hierarchy version they were created with, so a published plan always aggregates the way it did when it was approved.
- The **planning cube** is the cross product of hierarchies × time. The grid lets a user pick any level of each hierarchy as rows and any period granularity (week, month, quarter) as columns.
- Hierarchy node membership is denormalised into ClickHouse as arrays of ancestor IDs per series. This makes "all leaves under node X" a single indexed filter ([data platform §4](02-data-platform.md#4-serving-store-clickhouse)).

## 6. Invariants

These rules are enforced in code and covered by property-based tests ([testing strategy](../03-engineering/testing-strategy.md)):

1. **Coherence:** in any plan version, the value of an aggregate cell equals the sum of its leaf cells, for every hierarchy and every period. Aggregates are never stored independently of leaves.
2. **Append-only adjustments:** an `Adjustment` is never updated or deleted. An "undo" is a new compensating adjustment, while no later one overlaps ([ADR-0025](../02-adr/0025-keep-plan-edits-per-series.md)).
3. **Immutability of published plans:** once `published`, a plan version accepts no adjustments. Changes require a new version.
4. **Snapshot completeness:** each published plan creates exactly one frozen snapshot per configured lag before the first period of the horizon starts.
5. **Tenant scope:** every row in every store carries `tenant_id`, and every query filters by it.
6. **Non-negative demand:** plan values at leaf level are ≥ 0 unless the tenant enables returns-netting explicitly.
