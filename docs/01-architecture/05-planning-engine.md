# 05 · Planning Engine

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-25 |
| **Related** | [ADR-0009](../02-adr/0009-event-sourced-adjustments.md) · [Domain model](01-domain-model.md) · [Frontend §3](10-frontend.md#3-the-planning-grid) |

The planning engine turns a statistical forecast into an **agreed plan**. It is the part of the product planners use every day, so it must be fast, safe and fully traceable.

---

## 1. Concepts

| Concept | Meaning |
|---|---|
| **Plan version** | A working copy of the plan for a cycle. Built from a base forecast run, it holds several **measures** |
| **Measure** | A named layer of values per cell: `statistical` (read-only, from the run), `sales_input`, `marketing_input`, `consensus`, `budget`, `last_cycle_consensus`, and so on. Tenants can add custom input measures. |
| **Cell** | Value of a measure for one series × one period (leaf), or an aggregate over a scope (computed, never stored on its own) |
| **Scope** | A selection of leaves: a combination of hierarchy nodes and filters, plus a period range |
| **Adjustment** | An event that changes a measure over a scope |
| **Lock** | A scope whose leaf values may not be changed by disaggregation from above |

## 2. Plan version lifecycle

```mermaid
stateDiagram-v2
    [*] --> Draft: create from run or copy
    Draft --> InReview: submit for review
    InReview --> Draft: reopen
    InReview --> Published: approved in S&OP
    Published --> Frozen: horizon start, snapshots taken
    Published --> Superseded: newer version published
    Frozen --> Archived: retention policy
    Superseded --> Archived
```

- Creating a version **does not copy cells eagerly**. The new version starts with the base run's `statistical` measure and, if configured, *carries forward* the previous cycle's adjustments that are still in the horizon (re-applied as events, see §5.4).
- **Published versions are immutable.** That is what makes them auditable and what makes accuracy-at-lag meaningful.

**Implemented** (`horizon.modules.planning`, #29): the versions and their lifecycle, without plan values yet.

| Move | From → to | Permission |
|---|---|---|
| `POST /v1/plan-versions` | → draft | `consensus.edit` |
| `:submit` | draft → in review | `consensus.edit` |
| `:reopen` | in review → draft | `plans.publish` |
| `:publish` | in review → published | `plans.publish` |
| `:freeze` | published → frozen | `plans.publish` |

- **What it is made from.** A version is built on its scope's published forecast run (`409 run_not_published` for another), which it pins for good ([data platform §4.4](02-data-platform.md#44-forecast-retention-per-run)), and records the latest version of each hierarchy. It has a number within its scope. None of this ever changes.
- **One published version per scope.** Publishing another makes it superseded, in the same transaction. A frozen version stays frozen.
- **Moves.** Each one names the revision its caller read (`If-Match`), so an approver publishes only what they saw; `If-Match: *` asks for any revision. A move from another state is `409 plan_version_wrong_state`. The database refuses it too: the API's role may change only the state and its times, and triggers check the move and that nothing recorded before it changes.
- **In the web app** (#415), at `/plans`: making a version, and every move after a confirmation ([frontend §2](10-frontend.md#2-application-structure)).
- **Audit.** Each move is a `plan_version.*` event: `created`, `submitted`, `reopened`, `published`, `superseded`, `frozen`.
- **The grid** (#414): `POST /v1/plan-versions/{id}/grid:query` answers the version's numbers at any level of its hierarchies ([API §4](09-api-design.md#4-bulk-data-endpoints), [data platform §4.3](02-data-platform.md#43-grid-query-pattern)). Until versions have edits, there is one measure, `statistical`: the point forecast of the run. The web app shows it at `/plans` ([frontend §3](10-frontend.md#3-the-planning-grid), #30).
- **One demand type** (#427): every number of a plan is of one kind of demand (order, shipment, invoice, pos). A request about a plan whose run has several names one, or gets `422 demand_type_required`. `GET /v1/plan-versions/{id}` lists them in `demand_types`. The edits of #31 follow the same rule (`planning.domain.demand_types`).
- **Its ranges** (#418): `POST /v1/plan-versions/{id}/grid:ranges` answers the 80 % range of the same rows, by week, from the joint errors of their series ([forecasting §9](04-forecasting-engine.md#9-uncertainty-and-calibration)). They are those of the run's forecast, not of what planners edit.
- **Not yet:** the automatic freeze with its snapshots (#32), copying a version and carrying edits forward (#31), and archiving. Until #32, an approver freezes a version by hand, and it has no accuracy snapshot.

## 3. Event-sourced adjustments

All changes to plan values are **adjustment events** stored in PostgreSQL (`planning.adjustment`). Leaf values in ClickHouse (`plan_cell`) are a **materialised projection** of the base forecast plus the ordered events. See [ADR-0009](../02-adr/0009-event-sourced-adjustments.md).

```json
{
  "adjustment_id": "01JF8Q8Y2T3C4N9V6Y0X7Z1K2M",
  "plan_version_id": "0193f0a2-7c1e-7b44-9d0a-5e2f6c8b1a37",
  "seq": 1532,
  "base_seq": 1529,
  "measure": "consensus",
  "scope": {
    "product": {"node_ids": [7781]},          
    "location": {"node_ids": [102]},          
    "filters": {"abc_class": ["A", "B"]}
  },
  "periods": {"from": "2027-03-01", "to": "2027-05-31", "bucket": "M"},
  "operation": {"type": "set_total", "value": 120000, "unit": "units"},
  "disaggregation": {"method": "proportional", "basis": "statistical"},
  "reason_code": "promotion",
  "comment": "Easter campaign confirmed with key accounts",
  "author_id": "u_29f…",
  "created_at": "2027-02-10T14:03:11.204Z",
  "status": "applied",
  "result": {"leaf_count": 6421, "delta": 18350.0}
}
```

### 3.1 Why event-sourced

| Benefit | How it shows up in the product |
|---|---|
| Full audit trail for free | "Who changed March for Category X, and why?" is a query, not a forensic exercise |
| **Forecast Value Added** | Every event has an author, a stage and a measure, so accuracy can be attributed per stage and per person ([forecasting §10](04-forecasting-engine.md#10-accuracy-measurement-in-production)) |
| Undo / redo | Compensating events; selective undo of one person's changes |
| Replay on a new base | When a new statistical run arrives mid-cycle, adjustments can be replayed on the new base instead of being lost |
| Scenarios | A scenario is a fork: shared events up to a point, then its own events |

## 4. Operations

| Operation | Effect on the scope's leaves |
|---|---|
| `set_total` | Distribute a target total across leaves and periods |
| `delta` | Add / subtract a quantity, distributed |
| `scale` | Multiply by a factor (for example +8 %) |
| `set_each` | Set every leaf-period to a value (rare; mostly for zeroing) |
| `copy_measure` | Copy values from another measure (for example consensus := sales_input) |
| `apply_profile` | Reshape over time using a seasonal / launch profile while keeping the total |
| `paste_grid` | Bulk write from the clipboard or an Excel upload (a batch of `set_total` on leaf or aggregate cells) |

## 5. Adjustment engine

### 5.1 Disaggregation

When a user edits an aggregate, the change must be spread to leaves. Methods:

| Method | Basis | Typical use |
|---|---|---|
| `proportional` | Current values of a basis measure in the scope (default: the measure being edited; fallback: statistical, then history) | Most edits |
| `equal` | Equal split across leaves | New listings, rare |
| `history` | Proportional to history over a reference window | When current values are zero |
| `custom_weights` | Weights provided by an attribute or another measure | Allocation by store size, by target |

**Locks** are honoured: locked leaves keep their values; the change is spread over unlocked leaves only. If the whole scope is locked, the adjustment is rejected with a clear error.

**Zero-basis handling:** if the basis sums to zero in the scope, the engine falls back down the chain (current → statistical → history → equal) and records which fallback was used.

**Integer rounding (optional per tenant):** largest-remainder rounding keeps totals exact when values must be whole units.

### 5.2 Execution paths

```mermaid
flowchart TB
    REQ["Adjustment request"] --> AUTH["Authorize: role + data scope + stage permissions + locks"]
    AUTH --> SZ{"Estimated leaf-periods<br/>in scope"}
    SZ -- "≤ 20 k" --> SYNC["Inline in API request<br/>(target p95 < 500 ms)"]
    SZ -- "> 20 k" --> ASYNC["PropagateAdjustment workflow<br/>(target p95 < 3 s for 50 k leaves;<br/>progress events for larger)"]
    SYNC --> WRITE["Insert leaf cell versions to ClickHouse<br/>(plan_cell, adjustment_seq)"]
    ASYNC --> WRITE
    WRITE --> MV["Refresh affected roll-ups"]
    MV --> PUB["Publish plan_version.updated<br/>(Redis → WebSocket)"]
```

- **Ordering:** adjustments in a plan version are serialised by `seq` (a per-version sequence in PostgreSQL, taken with `SELECT … FOR UPDATE` on the version row). Two planners editing overlapping scopes are applied in order. Non-overlapping edits are applied in parallel; only the sequence allocation is serialised.
- **Consistency for readers:** a grid read includes the `seq` it reflects. The UI shows a subtle "updating…" state while its own adjustments are pending and refetches when the WebSocket reports the version has reached that `seq`.
- **Idempotency:** each adjustment request carries a client-generated ID; retries cannot double-apply.

### 5.3 Concurrency and conflicts

- Plans are **collaborative, not locked by user**. Data-scope permissions prevent most conflicts by design (sales regions edit their own regions).
- Every edit carries `base_seq`, the version sequence the planner's grid showed. If a cell in an **absolute** edit's scope (`set_total`, `set_each`, `lock`) was written after `base_seq`, the edit is rejected with `409 Conflict`, the current values and who changed them; the planner refreshes and re-applies. **Relative** edits (`delta`, `scale`) apply on top of the current values and report the cells that changed. The check runs in the transaction that assigns `seq`. See [ADR-0018](../02-adr/0018-reject-stale-plan-edits.md).
- Every edit, accepted or rejected, is visible in the cell history.
- **Presence**: the grid shows who else is viewing or editing the same scope (Redis presence keys with TTL).

### 5.4 Replay on a new base

If a new statistical run is attached to a draft version mid-cycle:

1. The engine re-materialises `statistical` from the new run.
2. It replays the version's events in order. `set_total` and `set_each` events keep their meaning (the planner's target stands). `delta` and `scale` events re-apply to the new base.
3. A **replay report** lists events whose effect changed by more than a threshold, so planners can review them.

## 6. Forecast Value Added (FVA)

Because each measure corresponds to a process step and every change is an attributed event:

- **Per stage:** accuracy of `statistical` vs `sales_input` vs `consensus` at the decision lag, against frozen snapshots.
- **Per person / team:** accuracy impact of the events each author created (counterfactual: the cell value with and without their events).
- **Per reason code:** for example "promotion" adjustments added +4 pp of accuracy on average; "target alignment" adjustments destroyed 6 pp.

The demand review page shows the FVA waterfall by default. This is one of Horizon's main differentiators: it turns S&OP arguments into evidence.

## 7. S&OP cycle workflow

```mermaid
flowchart LR
    D["Data gathering<br/>(sync, DQ, statistical run)"] --> DR["Demand review<br/>(inputs, consensus)"]
    DR --> SR["Supply review<br/>(constraints, inventory)"]
    SR --> PRE["Pre-S&OP / reconciliation<br/>(gaps, scenarios, financials)"]
    PRE --> EX["Executive S&OP<br/>(decisions)"]
    EX --> PUBL["Publish plan<br/>+ freeze snapshots"]
```

- A **cycle** is a long-running Temporal workflow (`SopCycleWorkflow`) that waits for stage completions, sends reminders, escalates overdue tasks and runs automatic steps (statistical run, snapshot freeze, summary generation).
- Each **stage** has owners, a deadline, a checklist, permitted measures (for example sales can only edit `sales_input` during demand review) and an exit approval.
- **Decisions** are first-class records: text, linked scopes and scenarios, owner, due date. They carry over to the next cycle's agenda until closed.
- Templates: monthly S&OP (5 stages), lightweight monthly demand review (2 stages), weekly S&OE check.

## 8. Scenarios (Phase 2)

- A scenario forks a plan version at its current `seq`. It shares the parent's events up to that point and then has its own.
- Assumption overrides are expressed as adjustments (for example "+15 % on category X from June") or as driver overrides that trigger a **scenario forecast run** (for example a price change, when price elasticity is available).
- Comparison views show the differences in units, revenue, margin, inventory and service, using the inventory module to project stock outcomes.
- The executive picks a scenario; it is merged back as a new plan version (fast-forward of events).

## 9. Financial projection

Plan values are converted to money with price and cost tables valid for each period: revenue, gross margin, and (with the inventory module) projected inventory value and working capital. Multi-currency tenants convert with a rate table per period (budget rates or forward rates). A **budget** measure can be loaded, and gap-to-budget is shown in every grid view (Phase 2).
