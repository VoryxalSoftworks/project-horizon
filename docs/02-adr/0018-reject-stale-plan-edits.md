# ADR-0018: Reject stale absolute plan edits

| | |
|---|---|
| **Status** | Accepted. Amends [ADR-0009](0009-event-sourced-adjustments.md). Amended by [ADR-0025](0025-keep-plan-edits-per-series.md): overlap is judged by scope |
| **Date** | 2026-12-10 |
| **Deciders** | Maintainers |
| **Related** | [Planning engine §5.3](../01-architecture/05-planning-engine.md#53-concurrency-and-conflicts) · [Overview §5.2](../01-architecture/00-overview.md#52-planner-adjustment-interactive) |

## Context

ADR-0009 orders plan edits by a per-version sequence, and the planning engine resolved overlapping edits as *last writer wins* per cell. Data scopes make overlaps rare, but when they happen a planner's number is silently replaced by an edit made on values they never saw. Plan numbers drive purchases and are later judged by Forecast Value Added, so a silent overwrite is costly and hard to explain afterwards.

## Decision

Every adjustment carries `base_seq`, the version sequence the planner's grid showed when the edit was made.

- **Absolute operations** (`set_total`, `set_each`, `lock`): if any cell in the edit's scope was written by an event with `seq > base_seq`, the API rejects the edit with `409 Conflict` and returns the current values, the conflicting events and their authors. The UI refreshes the scope and lets the planner re-apply.
- **Relative operations** (`delta`, `scale`): they apply on top of the current values, as before, and the response lists the cells that changed since `base_seq` so the UI can show them.

The check runs in the same transaction that assigns the new event's `seq`, so two concurrent edits cannot both pass it.

## Alternatives considered

| Option | Pros | Cons | Why not chosen |
|---|---|---|---|
| Last writer wins per cell (previous rule) | Simple, never blocks | Silent overwrites of numbers the author never saw | The cost of a wrong plan number is higher than a refresh |
| Reject every stale edit, relative ones too | One rule | Blocks harmless "+5 %" edits during busy reviews | Relative edits keep their meaning on new values |
| Pessimistic locks per scope | No conflicts at all | Planners block each other; abandoned locks | Contradicts collaborative planning; data scopes already prevent most overlaps |

## Consequences

- **Positive:** no silent overwrites; every published number was set by someone who saw the values it replaced; FVA attribution stays defensible.
- **Negative:** the API must find the last writer per cell in scope cheaply (an index on scope and `seq`); the UI needs a conflict and refresh flow.
- **Follow-ups:** implemented in `p1-adjustments`. Revisit if conflict rates in design-partner cycles exceed 1 % of edits.
- **Locks** (#506): a `lock` is refused over edits that its author had not seen, and not over other locks, which change no number. A lock and an unlock count as events that a later `set_total` has to have seen, since they change what it does to the free cells. Any planner may unlock.
