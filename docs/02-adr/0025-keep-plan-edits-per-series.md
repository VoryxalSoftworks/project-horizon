# ADR-0025: Keep what an edit adds, one row per series

| | |
|---|---|
| **Status** | Accepted. Amends [ADR-0009](0009-event-sourced-adjustments.md) and [ADR-0018](0018-reject-stale-plan-edits.md) |
| **Date** | 2026-12-24 |
| **Deciders** | Maintainers |
| **Related** | [Planning engine §3 to §5](../01-architecture/05-planning-engine.md#3-event-sourced-adjustments) · [Data platform §4.3](../01-architecture/02-data-platform.md#43-grid-query-pattern) · #31, #431 |

## Context

ADR-0009 keeps the leaf values of a plan in ClickHouse as `plan_cell`, a row per series, period and measure with the last value. The grid then measured what that costs: over 200,000 series × 52 weeks, a sum takes about 1.3 s with a row per cell, and 0.1 s with a row per series that holds its periods in an array. The limit is 300 ms.

Two more points of the earlier design met what was built since. The API holds only a read identity in ClickHouse (ADR-0016), so it cannot apply small edits inside the request. And "was any cell in scope written after `base_seq`" would need a read of the cells under the lock that orders the edits.

## Decision

- **The log stays the truth:** `planning.adjustments` in PostgreSQL, append-only, in the order of a sequence per plan version.
- **ClickHouse keeps what each edit adds:** `plan_edits`, one row per edit and series it changes, with the amount for every period. A number of the plan is the forecast plus those amounts, so every level adds up by construction. Nothing is overwritten.
- **Every edit is applied by the worker**, one after the other. It reads as the tenant's reader and inserts as its batch user, as every load does. No identity gains a right.
- **Two edits overlap when their scopes do:** their periods meet and, in each hierarchy, the nodes of one hold or are under those of the other. ADR-0018's check uses this, with the log and the hierarchy alone.
- **An undo is allowed only while no later edit overlaps** the one it undoes (#31).

## Alternatives considered

| Option | Pros | Cons | Why not chosen |
|---|---|---|---|
| `plan_cell`, a row per cell | As ADR-0009 drew it | 1.3 s for a sum over a large plan | Over the limit by four times |
| New values per series, the newest counts (`FINAL`) | Reads do not slow down with more edits | 1.0 s to write an edit of the whole plan against 0.4 s; the history of a number has to be worked out | Slower for one edit, and an undo needs the values of before |
| A write identity for the API | Small edits without a workflow's start | A wider right in the runtime that faces the internet | The time saved is not worth the right |
| Overlap by the cells that were written | Refuses exactly what overlaps | A read of ClickHouse under the version's lock | Scopes give a slightly stricter answer for nothing |

## Consequences

- **Positive:** the grid's query keeps its shape; the rows of an edit are its history and its undo; an edit is there whole or not at all: its rows are written in slices, each one insert of one block, and it counts once PostgreSQL has it as applied, after they are counted (amended by #477; it was one insert).
- **Negative:** reads slow down with the rows of edits. In a test inside ClickHouse, the top level took 96 ms without edits, 150 ms with one edit of the whole plan, and 441 ms with five of them and 500 small ones. Through the API, on 200,000 series, it took 203 ms with one edit of 180,320 of them (p95 231 ms). A total may be refused because of an edit whose scope meets its own only where no series is sold.
- **Limits:** an edit reads and writes a row per series, at most 2,000,000 of them, the design limit of a tenant; a larger one is refused. It was 1,000,000, the most that a tenant's reader answers, before edits were cut into slices (#477, [data platform §4.3](../01-architecture/02-data-platform.md#43-grid-query-pattern)). An edit of all of 2,000,000 series × 52 weeks and its fold took 42 to 52 s, with at most 220 MB in a query; one of 156 weeks was not measured. The worker applied one of 180,320 series in 2.6 s and one of 4,858 in 0.5 s, without the time a workflow takes to start.
- **Folds** (#31): when the rows of edits since the last one are over half of the run's series, the worker adds them all up into `plan_folds`, one row per series. The rows of each edit stay, so nothing above changes.
- **Order** (#476): new edits and folds go to `plan_edits_by_code` and `plan_folds_by_code`, with the same rows ordered by code within an edit ([data platform §4.3](../01-architecture/02-data-platform.md#43-grid-query-pattern)).
- **Rules** (#107): the log also keeps what an edit was shared by and its shares, and a series is added up in a fixed order, so a replay gives the same rows byte for byte. An edit made before has neither, and comes back equal but for the last bits of its floats. An edit of every series takes longer for it: 78 to 109 s with its fold at 2,000,000 × 52 on a busy machine, against 91 s for one without a rule in the same run. The sum of the rows of an edit is checked before it counts ([planning engine §5.1](../01-architecture/05-planning-engine.md#51-disaggregation)).
- **Locks** (#506): `lock` and `unlock` are events of the log, in the order of its sequence, and have no rows in ClickHouse. An edit is worked out with those in force at its place, so its rows say what it did around them, and a replay finds the same ones ([planning engine §5.6](../01-architecture/05-planning-engine.md#56-locks)). An edit of every series that meets a lock takes longer, since each series is looked at by period: 111 to 157 s with its fold at 2,000,000 × 52, against 51 to 105 s for one that meets none in the same run, and no more with 200 locks than with 20.
- **Follow-ups:** Revisit the worker's part if the time until an edit shows is over 1 s for small ones.
