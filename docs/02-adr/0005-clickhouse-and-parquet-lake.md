# ADR-0005: Parquet lake on S3 for facts, ClickHouse as serving store

| | |
|---|---|
| **Status** | Accepted |
| **Date** | 2026-12-09 |
| **Related** | [Data platform](../01-architecture/02-data-platform.md) · [Planning engine](../01-architecture/05-planning-engine.md) |

## Context

The data volume is dominated by time series: history, forecast quantiles per run, plan cells per version and measure. A large tenant reaches hundreds of millions of rows; the design limit is billions per tenant ([overview §8](../01-architecture/00-overview.md#8-scale-envelope)). Two very different access patterns exist:

1. **ML batch:** read whole panels of history, write whole forecast outputs. Throughput-bound, column-oriented, best from files.
2. **Interactive grid and analytics:** aggregate millions of leaf cells by arbitrary hierarchy levels and periods in under 300 ms, with frequent small updates from adjustments.

## Decision

- **S3 + Parquet** is the **source of truth for facts and ML outputs** (raw, curated snapshots, forecast runs, model artifacts). It is cheap, immutable and read natively by Polars, DuckDB, PyArrow and Ray.
- **ClickHouse** is the **serving store** for interactive and analytical queries: facts, forecasts, materialised plan cells, roll-ups and accuracy facts. It is fully **rebuildable** from the lake plus PostgreSQL.
- Start with plain Parquet and snapshot manifests in PostgreSQL. Adopt **Apache Iceberg** when schema evolution across many tables, SQL time travel, or external data sharing justify it.
- ClickHouse is self-hosted on EKS (Altinity operator) in sa-east-1 unless a managed offering is available in-region at a comparable total cost. Re-evaluate at each cell creation.

## Alternatives considered

| Option | Pros | Cons | Why not chosen |
|---|---|---|---|
| PostgreSQL only (with partitioning or TimescaleDB) | One store, simplest ops | Grid roll-ups over 100 M+ rows miss latency targets; large-tenant writes compete with OLTP | Fine for a prototype, not for the target scale |
| Snowflake / BigQuery / Redshift | Fully managed, elastic | Per-query cost and latency unsuited to interactive grids with many small queries; Redshift concurrency limits | Good for BI, wrong for a sub-second planning UI |
| Apache Druid / Pinot | Fast aggregations | More moving parts; weaker at updates and joins | ClickHouse is simpler to run and better at our join shapes |
| DuckDB per tenant in the API | Very fast, embedded | Not a shared multi-user server; concurrency and memory per pod | Used in workers and ML, not for serving |
| Custom in-memory cube | Ultimate speed | Enormous engineering effort | Not differentiating |

## Consequences

- Positive: ML reads cheap immutable files at full throughput; the grid gets sub-second aggregation; losing ClickHouse is an availability event, never a data-loss event.
- Negative: two stores to keep consistent (load workflows must be idempotent and tracked); ClickHouse operations expertise needed (upgrades, merges, Keeper); updates must be modelled as inserts (ReplacingMergeTree / versioned rows).
- Revisit when: a managed ClickHouse is available in-region at a good price (move to it), or Iceberg tooling makes ClickHouse-on-Iceberg viable for the serving path.
