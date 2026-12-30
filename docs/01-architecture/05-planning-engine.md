# 05 · Planning Engine

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-30 |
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
| **Lock** | A scope whose leaf values no edit may change, at whatever level it is made (§5.6) |

## 2. Plan version lifecycle

```mermaid
stateDiagram-v2
    [*] --> Draft: create from run or copy
    Draft --> InReview: submit, or the last sign-off of the demand review
    InReview --> Draft: reopen
    InReview --> Published: publish, or the last stage of its S&OP cycle
    Published --> Frozen: horizon start, snapshots taken
    Published --> Superseded: newer version published
    Frozen --> Archived: retention policy
    Superseded --> Archived
```

- Creating a version **does not copy cells eagerly**. The new version starts with the base run's `statistical` measure. One made from an earlier version also gets that one's edits, applied again as events (§5.4).
- **Published versions are immutable.** That is what makes them auditable and what makes accuracy-at-lag meaningful.

**Implemented** (`horizon.modules.planning`, #29): the versions and their lifecycle, without plan values yet.

| Move | From → to | Permission |
|---|---|---|
| `POST /v1/plan-versions` | → draft | `consensus.edit` |
| `:copy` (#433, §5.4) | any state; makes another version, a draft | `consensus.edit` |
| `:submit`, without a demand review (§2.1) | draft → in review | `consensus.edit` |
| `/demand-review:sign-off` of its last owner (§2.1) | draft → in review | `stages.approve` |
| `:reopen` | in review → draft | `plans.publish` |
| `:publish` | in review → published | `plans.publish` |
| `:freeze` | published → frozen | `plans.publish` |
| by itself, as the first period begins (#32) | published → frozen | – |

- **What it is made from.** A version is built on its scope's published forecast run (`409 run_not_published` for another; a copy may stay on the run of the version it is made from), which it pins for good ([data platform §4.4](02-data-platform.md#44-forecast-retention-per-run)), and records the latest version of each hierarchy. It has a number within its scope. None of this ever changes.
- **One published version per scope.** Publishing another makes it superseded, in the same transaction. A frozen version stays frozen.
- **Moves.** Each one names the revision its caller read (`If-Match`), so an approver publishes only what they saw; `If-Match: *` asks for any revision. A move from another state is `409 plan_version_wrong_state`. The database refuses it too: the API's role may change only the state and its times, and triggers check the move and that nothing recorded before it changes.
- **In an S&OP cycle** (§7, #45). While a running cycle has the version, only the cycle publishes it or sends it back to draft: `:publish` and `:reopen` are `409 plan_in_sop_cycle`. A version in no cycle moves as above.
- **Freezing by itself** (#32). The database records with the publication when, in `freezes_at`: 03:00 UTC on the first day of the plan's first period, which is midnight in São Paulo, or at once when that has passed. No caller chooses it. The scheduler starts `PlanFreezeWorkflow` then, and looks again an hour later. Until the freeze a newer version may supersede this one, and afterwards none does. The worker has no right to change a version: `planning.freeze_due_plan` freezes one that is due, on the database's clock.
- **The frozen version is its own snapshot.** Its run is pinned, and the rows of its edits are never overwritten, so the values for every lag stay as they were and nothing is copied.
- **In the web app** (#415), at `/plans`: making a version, and every move after a confirmation ([frontend §2](10-frontend.md#2-application-structure)).
- **Audit.** Each move is a `plan_version.*` event: `created`, `submitted`, `reopened`, `published`, `superseded`, `frozen`.
- **The grid** (#414): `POST /v1/plan-versions/{id}/grid:query` answers the version's numbers at any level of its hierarchies ([API §4](09-api-design.md#4-bulk-data-endpoints), [data platform §4.3](02-data-platform.md#43-grid-query-pattern)). It has two measures: `statistical`, the point forecast of the run, and `consensus`, the same with the version's edits (#431, §3). The web app shows it at `/plans` ([frontend §3](10-frontend.md#3-the-planning-grid), #30).
- **One demand type** (#427): every number of a plan is of one kind of demand (order, shipment, invoice, pos). A request about a plan whose run has several names one, or gets `422 demand_type_required`. `GET /v1/plan-versions/{id}` lists them in `demand_types`. The edits of #31 follow the same rule (`planning.domain.demand_types`).
- **Its ranges** (#418): `POST /v1/plan-versions/{id}/grid:ranges` answers the 80 % range of the same rows, by week, from the joint errors of their series ([forecasting §9](04-forecasting-engine.md#9-uncertainty-and-calibration)). They are those of the run's forecast, not of what planners edit.
- **Not yet:** archiving.

### 2.1 Demand review

**Implemented** (#110), through the API ([API §4](09-api-design.md#4-bulk-data-endpoints)) and on the page of a plan ([frontend §3](10-frontend.md#3-the-planning-grid), #525).

A draft can have a **demand review**: 1 to 10 owners and a deadline. Each owner signs the plan off, and the last sign-off moves it from draft to in review, in the same transaction. In an S&OP cycle (§7) it sends the plan to review during the demand stage. A cycle does not ask for one, and a plan outside a cycle can have one.

- **Who:** `consensus.edit` sets the owners and the deadline, on a draft. The owners are active members of the tenant whose role has `stages.approve`. Anybody else, of another tenant or of none, is the same `422 unknown_review_owner`. Somebody with both roles may sign a plan that they edited: the log says who did what.
- **Nobody signs what they did not see.** A sign-off names the `seq` of the numbers its owner read, and is `409 demand_review_stale` when the plan has a newer edit, `409 adjustments_pending` while edits are being applied. It counts while that edit is the newest: an edit, an undo or a lock after it means that everybody signs again. An edit that failed counts as one too.
- **Rounds.** Other owners start a new round, in which everybody signs again. Otherwise a planner could end a review by taking out whoever had not signed. `:reopen` starts one too, with the same owners and deadline. Another deadline alone does not.
- **The deadline** is in the future when it is set, within a year. After it, a draft is `overdue`, and is signed off as before. Whoever is away can then be replaced without moving the deadline. An owner who may approve no more stays until replaced, and cannot sign. The owners who have yet to sign get a notice a day before the deadline and as it passes (#45, §7).
- **Not submitted directly.** A plan with a demand review is not: `409 demand_review_open`. A plan without one is submitted as before. A copy (§5.4) is another plan and has none, so a customer that wants every plan reviewed gives each one its review.
- **The record.** `planning.demand_review_owners` has the owners of each round, and `planning.demand_review_sign_offs` who signed which `seq`, in which round and when. The API's role adds to them and changes nothing, also of a sign-off that no longer counts. The database takes one from an owner of the round only. They go with their plan version.
- **Audit:** `demand_review.set`, with the deadline, `demand_review.signed_off` and, with the last one, `plan_version.submitted`.

## 3. Event-sourced adjustments

All changes to plan values are **adjustment events** stored in PostgreSQL (`planning.adjustments`). What each one adds to the forecast is **projected** into ClickHouse (`plan_edits`), one row per series. See [ADR-0009](../02-adr/0009-event-sourced-adjustments.md) and [ADR-0025](../02-adr/0025-keep-plan-edits-per-series.md).

```json
{
  "id": "0193f0a4-51c2-7d10-b0a5-6f1d2c3b4a59",
  "seq": 1532,
  "base_seq": 1529,
  "operation": "set_total",
  "value": 120000,
  "scope": [
    { "hierarchy": "product", "level": 3, "codes": ["SNACKS"] },
    { "hierarchy": "location", "level": 2, "codes": ["SOUTH"] }
  ],
  "first": "2027-03-01",
  "last": "2027-05-31",
  "demand_type": null,
  "rule": "proportional",
  "reference_periods": null,
  "basis": "consensus",
  "reason": "Easter campaign confirmed with key accounts",
  "created_by": "u_29f…",
  "created_at": "2027-02-10T14:03:11.204Z",
  "status": "applied",
  "series": 6421,
  "delta": 18350.0,
  "error_code": null
}
```

**Implemented** (#431), through the API: `POST /v1/plan-versions/{id}/adjustments`, its `:preview`, and the list ([API §4](09-api-design.md#4-bulk-data-endpoints)). The scope is a cell of the grid: the levels and codes of its row, and the filters in force. There is one measure to edit, `consensus`. The database adds an edit only to a draft and only with the next `seq`, and nothing of it changes but how it ended, once. Each is a `plan_version.adjusted` event in the audit log, and so are a lock and its unlock, which are in the same log (§5.6). Later: reason codes, stages and other measures.

### 3.1 Why event-sourced

| Benefit | How it shows up in the product |
|---|---|
| Full audit trail for free | "Who changed March for Category X, and why?" is a query, not a forensic exercise |
| **Forecast Value Added** | Every event has an author, a stage and a measure, so accuracy can be attributed per stage and per person ([forecasting §10](04-forecasting-engine.md#10-accuracy-measurement-in-production)) |
| Undo / redo | Compensating events, while no later edit overlaps ([§5.5](#55-undo)) |
| Replay on a new base | When a new statistical run arrives mid-cycle, a new version takes the adjustments of the earlier one, applied to the new base (§5.4) |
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

`set_total`, `delta` and `scale` are implemented (#431), and `undo` (#31, [§5.5](#55-undo)).

## 5. Adjustment engine

### 5.1 Disaggregation

When a user edits an aggregate, the change is spread to its leaves by a rule, `rule`, that each edit names.

**Implemented** (#431, #107):

| Rule | The weight of a series | Typical use |
|---|---|---|
| `proportional` (default) | What it has in the plan | Most edits |
| `equal` | The same for all | New listings, rare |
| `reference` | What it sold in the last `reference_periods` before the plan: at most and by default one year, 52 weeks or 12 months | When current values are zero, or say nothing about how a group sells |

Three products have 60, 40 and 0 in the plan, and sold 100, 100 and 200:

| Rule | `set_total` 200 | `delta` +100 |
|---|---|---|
| `proportional` | 120, 80, 0 | 120, 80, 0 |
| `equal` | 66.67 each | 93.33, 73.33, 33.33 |
| `reference` | 50, 50, 100 | 85, 65, 50 |

- **`proportional` multiplies** the values of the scope by one factor, so a series at zero stays at zero. Nothing goes below zero, and a delta that takes away more than there is gets refused.
- **Zero basis.** Where the plan's values add up to zero in the scope, `proportional` falls back to the forecast, then to the history of the last year, then to equal shares. The preview says which, and the log records it (`basis`). A `scale` stops at the forecast: `422 nothing_to_spread`.
- **`equal` and `reference` share between series, and the shape over time stays:** each period keeps its part of the scope's total, in the plan or, when that is zero, in the forecast. When both are zero, every period has the same part.
- **`set_total` replaces, `delta` adds.** So under `reference`, a series that sells in the plan and sold nothing then goes to zero with a total, and stays as it is with a delta. The preview counts the series that leave zero and those that go to zero.
- **They only give.** A `scale`, or a `delta` below zero, is `proportional`: `422 invalid_adjustment` otherwise. In other shares it would leave some series below zero.
- **The reference never changes.** It is the demand of the data snapshot that the plan's run was made from, which stays while the plan does. A net return, or no record, weighs nothing. Where nothing was sold in the whole scope: `422 nothing_to_spread`.
- **Totals.** Values keep their decimals and nothing is rounded, so there is no remainder to place. The worker adds up the rows of each edit and fails one that is off by more than 0.01 of a unit, or 10⁻¹² of the total when that is more.
- **The log keeps the outcome:** `basis`, and the shares that were worked out, kept before the first row is written. With them, and with each series added up in a fixed order, a replay gives the same rows byte for byte. Edits made before #107 have no rule in the log: they are proportional, stop at the forecast, and come back equal but for the last bits.
- An edit is of one demand type: with several in the plan, the request names it (`422 demand_type_required`).

**Later:** weights from an attribute or another measure (`custom_weights`), for an allocation by store size or by target.

**Locks** (#506, [§5.6](#56-locks)): locked leaves keep their values, and the others carry all of the change.

**Integer rounding (later, optional per tenant):** totals stay exact when values must be whole units.

### 5.2 Execution

- **One path** (#431, [ADR-0025](../02-adr/0025-keep-plan-edits-per-series.md)). The API checks the edit, adds it to the log as `pending` and answers `202`. `PlanEditsWorkflow` applies it: it adds the edit's rows to `plan_edits` and marks it `applied`, with the series it changed and what it added, or `failed`.
- **Ordering:** the edits of a version are applied one after the other, in the order of `seq`, taken under a lock on the version's row. Each workflow applies every edit that still waits before its own, so none is left behind by a workflow that was lost.
- **Consistency for readers:** a grid read includes the `seq` that its numbers have, and whether later edits are still being applied. The targets stay those of [frontend §3](10-frontend.md#3-the-planning-grid): under 1 s for small scopes, and under 3 s for 50,000 series.
- **Idempotency:** a request carries an `Idempotency-Key`; retries cannot apply twice.
- **Submission** waits for the edits: `409 adjustments_pending`.
- **Many edits** are folded into one row per series, so reads stay fast, also between edits that are applied one after the other, as those of a copy (§5.4), and the log can make every row again ([data platform §4.3](02-data-platform.md#43-grid-query-pattern)).
- **Live** (#109, [API §5](09-api-design.md#5-events-websocket-and-webhooks)): whoever has the version open is told when it has a new edit, when edits were applied, and when its state or its demand review changed.

### 5.3 Concurrency and conflicts

- Plans are **collaborative, not locked by user**. Data-scope permissions prevent most conflicts by design (sales regions edit their own regions).
- Every edit carries `base_seq`, the version sequence the planner's grid showed. If a later edit overlaps the scope of an **absolute** one (`set_total`, `set_each`, `lock`), it is rejected with `409 Conflict`, the current values and who changed them; the planner refreshes and re-applies. **Relative** edits (`delta`, `scale`) apply on top of the current values and report the later edits. Two edits overlap when their periods meet and, in each hierarchy, the nodes of one hold or are under those of the other. The check runs in the transaction that assigns `seq`. See [ADR-0018](../02-adr/0018-reject-stale-plan-edits.md).
- Every edit, accepted or rejected, is visible in the cell history.
- **Live, and still by `seq`** (#109). What arrives live is the version's `seq`, never a number to overwrite. A dialog that is open keeps the `base_seq` of the numbers its planner saw, and says that the plan changed, so the refresh behind it cannot hide a conflict.
- **Presence** (#109): the grid shows who else of the tenant has the version open, the cell they are on, and whether they are editing it. It is told to people with the same version open and to nobody else, and is neither stored in PostgreSQL nor audited ([API §5](09-api-design.md#5-events-websocket-and-webhooks)).

- **From Excel** (#143). The [add-in](../04-operations/excel-add-in.md) puts the numbers of a plan version in a sheet, and the workbook keeps the `seq` that they are of. Each cell that the planner changes is a `set_total` of its own, shared `proportional`, through the routes that the grid uses, so the permissions, the locks and the audit are the same.
  - Before anything is sent, a preview shows each change: the number read, the number now and the new one, with the grid's warnings. A cell whose number changed after the sheet was read shows the edits made since, and is sent only after a tick of its own.
  - A cell that is refused, with `409 adjustment_stale` or for a lock, stops alone: the others are applied. A sheet is not one transaction.
  - A cell whose earlier edit is still being applied waits for it.

### 5.4 Replay on a new base

**Implemented** (#433): `POST /v1/plan-versions/{id}:copy` makes a new draft from an earlier version, on the same run or on the newer one that its scope has published. A version never changes its run (§2), so the edits go to a new version and the earlier one stays as it is, whatever its state.

- **What is copied.** The edits that the version's numbers have, in their order, into the log of the new one: each has its own `seq` there and names the one it came from (`carried_from`). An edit that failed is left out, and so are an edit and its undo, both. The scope, periods, value, rule, reason and author stay. From there on they are edits of the new version: they can be undone, and nothing of that reaches the earlier one.
- **Whole and once.** The version (`based_on`) and its edits are one transaction, with the earlier version locked. While that one has edits to apply, the answer is `409 adjustments_pending`. The database refuses an edit carried twice into one version.
- **They are applied as any edit is** (§5.2), after the version's run and hierarchies are loaded. Until then the grid says `pending`. A grid query asks again for edits that have waited over 30 s, since what applies them may have been lost.
- **On the same run** the new version has the same hierarchy versions, and so the same numbers at every level.
- **On a newer run** it has the latest hierarchy versions. `set_total` keeps the planner's target. `scale` multiplies the new forecast and `delta` adds its amount to it. The shares of a rule are worked out again: `reference` looks at as many periods, right before the new run. A scope is its codes: an item that has moved to another category is in the edits of that one.
- **Periods that the newer run does not have.** `scale` applies to those that are left. A total or a delta needs all of its periods: put on fewer, it would raise them more than its author asked, so it fails with `periods_gone`. So does an edit with no period left, and every edit when the runs have different buckets.
- **One demand type.** An edit made where the run had one type names it in the copy, so it is not spread over the types that a newer run adds. Where the run had none, and the newer one has several, the edit fails with `demand_type_required`.
- **The report:** `GET …/carried-adjustments` lists the copied edits that failed, with the reason, those that fell back to another `basis` than in the earlier version, and those whose effect, what they add in all, changed by more than `threshold`, 10 % of what they added in the earlier version unless asked otherwise. It waits for all of them (`409 adjustments_pending`).

The page of a plan version makes the copy and shows the report ([frontend §2](10-frontend.md#2-application-structure)).

### 5.5 Undo

**Implemented** (#31): `POST …/adjustments/{id}:undo`.

- An undo is a new event, `undo`, that names the edit it takes back (`undoes`) and has its scope and periods. It takes away exactly the rows that the edit added, so the numbers are those of before.
- **Only while nothing stands on the edit.** After × 2 and then × 0.1, taking the × 2 away would leave less than zero. So a later edit that overlaps refuses it: `409 adjustment_built_on`, with those edits. They are undone first, the newest first. An edit and its own undo, both later, count for nothing.
- An undo can be undone, under the same rule.
- While the edit, or a later one of its scope, is being applied, the answer is `409 adjustments_pending`. A failed edit changed nothing, so there is nothing to undo.
- It needs `consensus.edit` and a draft, as an edit does.
- A lock made after the edit, over the same cells and still in force, stands on it too: the undo would change them. It is unlocked first.

### 5.6 Locks

**Implemented** (#506, #508, #520), through the API: `POST /v1/plan-versions/{id}/locks`, `GET …/locks`, `POST …/locks/{lock_id}:unlock`, `grid:locks` for the grid and `locks:query` for the locks of a cell ([API §4](09-api-design.md#4-bulk-data-endpoints)), and in the grid ([frontend §3](10-frontend.md#3-the-planning-grid)).

A lock has a scope, periods and a demand type, as an edit has. No edit changes the cells inside it, whoever makes it and at whatever level, also right on the cell.

**The total is the one that was asked, and the locks only change who carries the difference.** A, B and C have 50, 30 and 20, and A is locked. B and C sold 100 and 300:

| Edit | `proportional` | `equal` | `reference` |
|---|---|---|---|
| `set_total` 120 | 50, 42, 28 | 50, 35, 35 | 50, 17.5, 52.5 |
| `delta` +20 | 50, 42, 28 | 50, 40, 30 | 50, 35, 35 |
| `scale` × 1.2 | 50, 42, 28 | – | – |

- **Weights, shape and fallbacks are those of the cells that are not locked.** A series locked in March takes part in April. Under `equal` and `reference`, each period has the part that its free cells have in the free total, shared between the series that are free there. A period where no series can take a part leaves it to the others.
- **No room:** `409 scope_locked` when every cell is locked, and `409 locks_exceed_total` when the locked ones have more than the total asked, which is then the lowest possible (`locked`). While an unlock of the scope is still being applied, the answer is `409 adjustments_pending` instead. The worker checks again when the edit's turn comes, and an edit that no longer fits fails with the same code. The preview says what the locked cells have and how many series are locked, whole or in part.
- **An event of the log.** `lock` and `unlock` are operations of `planning.adjustments`, with a `seq` of their own and no rows in ClickHouse. An edit obeys the locks made before it and not taken away before it. So a replay gives the same bytes, whatever was locked or unlocked later.
- **Absolute, as a total is** ([ADR-0018](../02-adr/0018-reject-stale-plan-edits.md)): a lock over edits that its author had not seen is `409 adjustment_stale`, and so is a `set_total` over a lock or an unlock.
- **Who:** `consensus.edit` on a draft, with a reason. Any planner unlocks what another locked, or the lock of someone on leave would stop the plan. A lock is not undone but unlocked, and an unlock is not undone either.
- **A new version** (§5.4) gets the locks and unlocks in their places between the edits. A lock taken away with no edit in between is left out. On a newer run, the protection is copied and not the number: a cell with an agreed total keeps it, since the total is an edit, and one that only had the forecast gets the new forecast. A lock holds those of its periods that the new run has; with none it fails with `periods_gone`, and with no series of its scope with `nothing_to_spread`, and is in the report.
- **What it costs.** Only the locks whose scope and periods meet the edit's are looked at; with none, the edit sends the same queries as before there were locks. Each of the others is a bit of a number that ClickHouse works out for a series with a lookup per level that the locks name, so the cost is that of meeting any lock, and does not grow with their number ([data platform §4.3](02-data-platform.md#43-grid-query-pattern)). A version has at most 200 in force: `409 too_many_locks`, also when they name too many codes.
- **Which locks hold a cell** (#520): those whose periods meet the cell's and that have a series in it. The log and the hierarchies leave out the locks that cannot, and with none left the store is not asked. For all the others one query of ClickHouse puts together the bits of the cell's series: a lock of a region and a cell of a product meet by their scopes, and only the store knows whether the product is sold there. A series counts in every period of the run, also at zero, as in `grid:locks`.

### 5.7 Comments

**Implemented** (#108, #509), through the API ([API §4](09-api-design.md#4-bulk-data-endpoints)) and in the grid ([frontend §3](10-frontend.md#3-the-planning-grid)).

A comment is on **cells** (a scope, periods and a demand type, as an edit has) or on an **event of the log**, an edit or a lock. Others reply to it, one level deep. It has up to 2,000 characters of plain text.

- **The same cells are found by any path.** The scope is kept in one way of saying it: a level that says no more than a lower one of its hierarchy is left out. An item inside its category, or alone, is one cell. Periods are not part of it: a month shows the comments on its weeks.
- **Nothing moves.** A version never changes its hierarchies, so a comment stays on what it was written on. A new version (§5.4) does not copy comments: `based_on` and `carried_from` say where to read the earlier ones.
- **In any state of the plan,** also a published one: a comment changes no number. They go with their plan version.
- **Who:** `comments.write` writes and `data.read` reads. An API key does neither. A comment does not change. Its author deletes it, or a tenant admin (`users.manage`): the text and the mentions are gone, and while something replies to it an empty place stays.
- **Mentions,** at most 10, are of active members of the tenant whose role may see the plan. Anybody else, of another tenant or of none, is the same `422 unknown_mention`. The text has `@[1]` in the place of the first one, and the user's id is beside it. They get a notice, and so do the others of the thread and whoever made the edit ([security §9.1](08-multi-tenancy-and-security.md#91-notifications)). Nobody is told who, when the event is handled, is no longer an active member that may see the plan.
- **Bounds:** 10,000 comments in a version and 200 replies to one, those that were deleted included: `409 too_many_comments`.
- **Audit:** `plan_comment.added` and `plan_comment.deleted`, with ids and counts and never the text.

## 6. Forecast Value Added (FVA)

Every change is an attributed event, so once it is known what was sold, the plan can be scored edit by edit.

**Implemented** (#32), through the API: `GET /v1/plan-versions/{id}/fva` ([API §4](09-api-design.md#4-bulk-data-endpoints)). It has the error of the forecast, that of the plan and what each adjuster added, at each level of each hierarchy or for each series on its own. The page of a plan shows it (#543, [frontend §3](10-frontend.md#3-the-planning-grid)).

A *cell* is one node of the level in one period. `A` is what was sold, `V0` the statistical forecast and `Vk` the plan after its k-th edit, each summed over the series of the node first.

- `error(V) = Σ over cells |V − A|`, and `WAPE(V) = error(V) / Σ A`.
- **An edit is judged in its place in the log:** it adds `|V(k−1) − A| − |Vk − A|` in each cell. What an adjuster added is the sum over their edits, divided by `Σ A`. The parts add up to `WAPE(forecast) − WAPE(plan)`. Where `Σ A` is not above zero there are units and no percentage.
- **Not "the plan without their edits".** With a forecast of 100, one adds 50, another sets the total back to 100, and 100 are sold. Without the first edit the plan would be 50, so the mistake would score +50. In order, it has −50 and the correction +50.

One period, a category with four SKUs. P1 adds 30 to A, then P2 sets B to 40:

| SKU | Forecast | After P1 | After P2 = plan | Sold |
|---|---|---|---|---|
| A | 80 | 110 | 110 | 100 |
| B | 70 | 70 | 40 | 50 |
| C | 10 | 10 | 10 | no record: left out |
| D | 20 | 20 | 20 | 5, censored: left out |

| Level | WAPE of the forecast | P1 | P2 | WAPE of the plan |
|---|---|---|---|---|
| SKU | 26.67 % | +6.67 pp | +6.67 pp | 13.33 % |
| Category | 0 % | −20.00 pp | +20.00 pp | 0 % |

The same edits help at one level and cancel out at the other, so each level has its own answer.

**What counts**

- **Frozen plans only,** against the newest demand snapshot of their run's grain.
- **The first 13 weeks, 3 months or 28 days** of the plan, by its bucket. Of those, a period counts when it had ended by the time the snapshot was made, is not after the last period that the snapshot has, and began after the plan was published: later than that it was no prediction.
- **Missing and censored** series are left out of a period on every side: forecast, plan and sold. The answer has how many. A stockout that only a forecast run found is not marked in the snapshot, so that period counts.
- **An edit and its undo** count for nobody, nor does one that failed. A copied edit (§5.4) is of whoever made it. Locks change no number.
- **Corrections** of the demand replace the whole result, until 8 weeks after those first periods. In the week after that there is one last look, for what arrived since, and then the result is `final`.
- **Series outside a hierarchy** are one node at its levels from 2 up, as they are one row of the grid. Their errors cancel out there as those of any node do.

**When there is no result**, the answer's `awaits` says why (#543):

| `awaits` | The plan |
|---|---|
| `freeze` | is not frozen |
| `period` | has no period that counts and is over. `expected_from` is the day on which the first one is |
| `demand` | has such a period. Its demand has not arrived, or the comparison of the day has not run |
| `published_late` | was published after the last of its first periods began, so none counts |
| `demand_late` | got no demand until a week after its corrections ended, and is not looked at any more |
| `level` | has a result, and not at the level asked for |
| null | was not loaded since it froze: its periods are not known |

**How it is worked out.** `PlanAccuracyWorkflow` runs once a day per tenant (03:30 UTC) on the projection queue. It compares the plans that have a newer snapshot, each at most once a week, one after the other. The worker reads the series in slices of about 100,000, and adds up the nodes that several slices share from its temporary disk ([data platform §4.3](02-data-platform.md#43-grid-query-pattern)). First it loads what the grid needs of the plan, where that is not there. The series and the members of the hierarchies have to be as many as were loaded, and in each slice the edits have to add up to what the grid reads. If not, the comparison fails and the earlier result stays. A plan that fails does not stop the others. The results are in PostgreSQL, `planning.plan_accuracy` and `planning.fva_results`, with a row per demand type, level and adjuster.

**Who sees it.** `data.read` sees the plan as a whole. What one person's edits did is about their work: `plans.publish` sees it by adjuster, and anybody else their own part and the others' as one. That is no secret from who knows that only one other person edited the plan: the total less the own part is theirs. An API key gets no adjusters.

**Later:** the naive forecast as the first layer, a score per stage (`sales_input`, `marketing_input`), per reason code and over several plans. The demand review page is to show the waterfall by default.

## 7. S&OP cycle

```mermaid
flowchart LR
    DR["Demand<br/>(the plan is in review)"] --> SR["Supply"]
    SR --> PRE["Pre-S&OP"]
    PRE --> EX["Executive"]
    EX --> PUBL["Publish<br/>(the plan is published)"]
```

**Implemented** (`horizon.modules.sop`, #45), through the API ([API §4](09-api-design.md#4-bulk-data-endpoints)). The screen is #603.

A **cycle** takes one plan version of a scope through five stages, always these and in this order, and ends with its publication. A scope has one cycle a month, besides cancelled ones. Several months can run at once, each with a plan of its own.

| What | Permission, besides being named |
|---|---|
| Make a cycle, set the owners and the deadline of a stage, cancel it | `sop_templates.configure` |
| Give it its plan, during the demand stage | `consensus.edit` |
| Pass a stage | an owner of it, with `stages.approve`; for the publish stage `plans.publish` too |
| Reopen a stage, with the reason | `plans.publish` |
| Make, change or cancel a task | an owner of its stage, with `comments.write`; or `sop_templates.configure` with it |
| Mark a task done, or not done | its assignee or an owner of its stage, with `comments.write` |

- **The gate of a stage.** Any one of its 1 to 10 owners passes it, in turn, when none of its tasks is open and the cycle's plan is in review. The plan gets there as any other does: submitted, or signed off in its demand review (§2.1). Passing the demand stage records the plan's revision, and every later gate asks for that revision, so all of them pass the same plan.
- **The publish stage publishes.** In one transaction the stage is passed, the plan is published as `:publish` would (§2) and the cycle ends. Meanwhile nobody else publishes or reopens that plan: `409 plan_in_sop_cycle`. A cycle takes the plan under the plan's own lock, so of a direct publication and a cycle that takes the plan at once, one is refused. Two owners who pass at once pass once.
- **Reopening.** A stage that was passed can be reopened until the publication. It and the ones after it that were passed are passed again, in a new round. Reopening demand sends the plan back to draft, where its demand review starts a new round. It can be done as soon as the plan is in review, also before the stage is passed.
- **Cancelling** ends the cycle and leaves the plan as it is. It is then published or reopened by itself.
- **Owners** are active members who may pass their stage when they are named. Who may no longer do it stays until replaced, and cannot pass it.
- **Deadlines** are in the future when set, within a year, and in the order of the stages. A deadline that has passed blocks nothing: the stage is `overdue`.
- **Tasks**: at most 50 for a stage, each with a title, one assignee who may comment and, if wanted, a deadline. They end done or cancelled. The tasks of a stage that was passed no longer change.
- **Reminders** ([security §9.1](08-multi-tenancy-and-security.md#91-notifications)). A day before a deadline, and as it passes, the owners of a stage that was not passed, the assignee of an open task and the owners of a demand review who have yet to sign get a notice (`deadline_soon`, `deadline_passed`), in the app and by mail as they chose. Each open deadline is a row of `core.due_work`, written in the transaction that sets it, and the scheduler ([ADR-0020](../02-adr/0020-scheduled-tenant-starts.md)) looks at it when it is due. Whom it tells is read as the notice is made. With less than a day left the first notice goes at once. A stage or a task that is reopened after its deadline is told at once that the deadline has passed, until somebody sets another. Another deadline or another round is told again.
- **Why no workflow waits.** A cycle lasts a month or more. A tenant grant, which each activity needs, lasts seven days at most ([ADR-0016](../02-adr/0016-tenant-context-and-least-privilege-credentials.md)). So the state is in PostgreSQL, each step is one request, and what comes with time is the scheduler's.
- **The record.** `sop.stage_moves` has who passed or reopened what, when, in which round, with which revision of the plan and why. The API's role adds to it and changes nothing. Cycles are kept until the tenant is erased. When retention deletes the plan, its cycle stays without it.
- **Audit:** `sop_cycle.created`, `.planned` and `.cancelled`; `sop_stage.set`, `.passed` and `.reopened`; `sop_task.created`, `.changed`, `.completed`, `.reopened` and `.cancelled`; and the plan's own `plan_version.*`. They have ids and no title or reason.

**Not built yet:** templates (a monthly demand review of two stages, a weekly S&OE check), checklists, rights that depend on the stage (sales edits `sales_input` only during demand), automatic steps such as the summary, and **decisions** as records of their own, with an owner and a date, that go on to the next cycle.

## 8. Scenarios (Phase 2)

- A scenario forks a plan version at its current `seq`. It shares the parent's events up to that point and then has its own.
- Assumption overrides are expressed as adjustments (for example "+15 % on category X from June") or as driver overrides that trigger a **scenario forecast run** (for example a price change, when price elasticity is available).
- Comparison views show the differences in units, revenue, margin, inventory and service, using the inventory module to project stock outcomes.
- The executive picks a scenario; it is merged back as a new plan version (fast-forward of events).

## 9. Financial projection

Plan values are converted to money with price and cost tables valid for each period: revenue, gross margin, and (with the inventory module) projected inventory value and working capital. Multi-currency tenants convert with a rate table per period (budget rates or forward rates). A **budget** measure can be loaded, and gap-to-budget is shown in every grid view (Phase 2).
