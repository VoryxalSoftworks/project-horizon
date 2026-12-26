# ADR-0009: Event-sourced plan adjustments

| | |
|---|---|
| **Status** | Accepted. Amended by [ADR-0018](0018-reject-stale-plan-edits.md): stale absolute edits are rejected instead of last writer wins; and by [ADR-0025](0025-keep-plan-edits-per-series.md): ClickHouse keeps what each edit adds, one row per series, instead of `plan_cell` |
| **Date** | 2026-12-09 |
| **Related** | [Planning engine](../01-architecture/05-planning-engine.md) · [ADR-0005](0005-clickhouse-and-parquet-lake.md) |

## Context

Planners change the plan at any level of any hierarchy; changes spread to thousands of leaves. We need full traceability (who changed what, when, why), undo, collaboration, FVA per stage and person, the ability to re-apply edits on a new statistical baseline, and scenarios that fork a plan.

## Decision

Store every plan change as an **append-only adjustment event** in PostgreSQL (`planning.adjustment`), ordered by a per-plan-version sequence. Leaf cell values in ClickHouse (`plan_cell`) are a **materialised projection** of the base forecast plus the ordered events, tagged with the sequence number of the event that last wrote each cell. Aggregates are always computed from leaves.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Mutable cell table with an audit trigger | Audit exists but replay, FVA attribution and scenario forking become forensic work; triggers on billions of cells are impractical |
| Store only aggregates edited, compute leaves on read | Reads become expensive and complex; disaggregation semantics depend on read-time state |
| CRDT-based collaborative cube | Elegant for offline merging, but much more complex than needed; our conflicts are rare thanks to data scopes |

## Consequences

- Positive: audit, undo, FVA, replay and scenarios all fall out of one model; ClickHouse can be rebuilt from the log; events are small (scope + operation), not cell dumps.
- Negative: propagation is a write-amplifying projection (one event → many cell writes), so we need a fast propagation path and good batching; replay semantics per operation type must be defined and tested carefully (property-based tests on coherence invariants).
