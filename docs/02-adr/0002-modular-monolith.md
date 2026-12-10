# ADR-0002: Modular monolith with multiple runtime roles

| | |
|---|---|
| **Status** | Accepted. Amended by [ADR-0014](0014-separate-ingestion-gateway.md) |
| **Date** | 2026-12-09 |
| **Related** | [Overview §4](../01-architecture/00-overview.md#4-modules-inside-the-monolith) · [Repository structure](../03-engineering/repository-structure.md) |

## Context

The team will be 6 to 16 engineers over 24 months. The product has about a dozen bounded contexts (planning, forecasting, inventory, S&OP…) that share a lot of data and often change together. Workloads differ a lot: low-latency API requests, medium batch jobs (ingestion, propagation) and heavy, parallel ML compute.

## Decision

Build **one Python codebase** (the `horizon` package) organised as **modules with enforced boundaries**, deployed as several **runtime roles** from the same image:

- `api`: FastAPI server.
- `worker`: Temporal worker for ingestion, planning, inventory and export activities.
- `ml`: Ray workers for forecasting and optimization.
- `copilot`: LLM orchestration.

Boundaries are enforced with `import-linter` contracts in CI: a module may import only another module's `api.py`. Each module owns its tables (in its own PostgreSQL schema). Communication between modules is through public interfaces or outbox events.

The Bridge Agent (Go) and the web app (TypeScript) are separate deployables by nature.

## Alternatives considered

| Option | Pros | Cons | Why not chosen |
|---|---|---|---|
| Microservices per bounded context | Independent scaling and deploys | Network calls, distributed transactions, 10+ pipelines, platform work a small team cannot afford | Premature; most of our scaling needs are per *role*, not per *domain* |
| Plain monolith with no boundaries | Fastest start | Turns into a tangle in 12 months; hard to split later | Boundaries cost little to enforce from day one |
| Separate ML service in its own repo | Clear ownership for ML | Duplicated domain models, versioning friction | Shared domain types are valuable; Ray already isolates ML at runtime |

## Consequences

- Positive: one place for domain types; refactoring across modules is a single pull request; one CI pipeline; each role scales independently.
- Negative: one bad dependency affects every role (mitigated by lean images per role using dependency groups); release cadence is shared.
- Revisit when: a module needs a different language, a very different release cadence, or a separate team owns it end to end. The most likely first candidate is the forecasting engine.
