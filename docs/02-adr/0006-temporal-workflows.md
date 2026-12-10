# ADR-0006: Temporal for workflow orchestration

| | |
|---|---|
| **Status** | Accepted |
| **Date** | 2026-12-09 |
| **Related** | [Overview §5](../01-architecture/00-overview.md#5-key-flows) · [Planning engine §7](../01-architecture/05-planning-engine.md#7-sop-cycle-workflow) |

## Context

Most of Horizon's work is long-running and multi-step: ingestion (receive → conform → validate → commit → load), forecast runs (a dozen steps that fan out over thousands of partitions), adjustment propagation, replenishment, exports, and the S&OP cycle itself, which lasts weeks and waits for human approvals. These processes must survive deploys, crashes and spot interruptions, retry safely, and be visible to users and support.

## Decision

Use **Temporal** (Temporal Cloud, reached through PrivateLink) as the single orchestration engine. Workflows are written in Python with the Temporal SDK, in the same codebase. Every user-visible "job" corresponds to a workflow. Workflow payloads are encrypted with a tenant-keyed codec, so Temporal Cloud stores only ciphertext.

## Alternatives considered

| Option | Pros | Cons | Why not chosen |
|---|---|---|---|
| Celery + Redis / RabbitMQ | Familiar, simple | No durable multi-step state; retries and fan-out are hand-built; no history | We would rebuild a worse Temporal |
| Airflow | Mature for data pipelines | Schedule-centric DAGs; poor at per-tenant, user-triggered, long-waiting workflows | Wrong shape for product workflows |
| Dagster / Prefect | Good data asset model | Better for internal data pipelines than for product features with human waits | Considered for internal analytics only |
| AWS Step Functions | Managed, serverless | JSON state language, AWS lock-in, awkward local development, cost per transition at fan-out scale | Developer experience and testability |
| Self-hosted Temporal | No vendor fee | Running Temporal + its database is real operational work | Revisit at scale if cost justifies |

## Consequences

- Positive: retries, timeouts, idempotency and visibility out of the box; human-in-the-loop workflows (approvals) are natural; local development with the Temporal dev server; deterministic workflow tests.
- Negative: workflow code must be deterministic (enforced by the SDK sandbox and reviews); a vendor dependency in the critical path (mitigated: outbox fallback, see [reliability §5](../01-architecture/12-observability-and-reliability.md#5-resilience-patterns)); team needs Temporal training.
