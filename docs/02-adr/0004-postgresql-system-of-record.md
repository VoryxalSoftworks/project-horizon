# ADR-0004: PostgreSQL as system of record, with row-level security

| | |
|---|---|
| **Status** | Accepted. Amended by [ADR-0016](0016-tenant-context-and-least-privilege-credentials.md) |
| **Date** | 2026-12-09 |
| **Related** | [Data platform §5](../01-architecture/02-data-platform.md#5-postgresql) · [Security §4](../01-architecture/08-multi-tenancy-and-security.md#4-tenant-isolation) |

## Context

We need a transactional store for tenants, users, master data, configurations, plan versions, the adjustment event log, S&OP workflow state and audit. It must support strong consistency, rich queries, and a second, independent layer of tenant isolation.

## Decision

Use **Amazon Aurora PostgreSQL 16** as the system of record for all state. One database, one schema per module. **Row-level security** on every tenant-scoped table, keyed on a transaction-local setting (`app.tenant_id`) set by the application from the authenticated context. The application role cannot bypass RLS.

Time-series facts at volume (history, forecasts, plan cells) are **not** stored in PostgreSQL ([ADR-0005](0005-clickhouse-and-parquet-lake.md)).

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Standard RDS PostgreSQL | Viable and cheaper at small scale. Aurora chosen for faster failover, storage auto-scaling and fast cloning for staging. Revisit if cost dominates. |
| Database per tenant | Strong isolation, but migrations and operations scale with tenant count; kept as the "dedicated cell" option instead |
| Schema per tenant | Catalogue bloat with hundreds of tenants; migration fan-out; RLS achieves the isolation goal with less overhead |
| MySQL / DynamoDB | No RLS equivalent (MySQL); poor fit for relational, query-rich workloads (DynamoDB) |

## Consequences

- Positive: mature, well-known; RLS gives defence in depth; transactional outbox pattern available.
- Negative: RLS adds a small planning overhead and must be tested on every table (automated check in CI and nightly in staging). Connection pooling must preserve `SET LOCAL` semantics (transaction-mode pooling with RDS Proxy or PgBouncer, setting the tenant per transaction).
