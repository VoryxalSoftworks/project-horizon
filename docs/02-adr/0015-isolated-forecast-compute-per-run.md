# ADR-0015: Isolated forecast compute: one tenant per Ray cluster, one cluster per run

| | |
|---|---|
| **Status** | Accepted. Amends [ADR-0007](0007-ray-for-distributed-ml.md) |
| **Date** | 2026-12-10 |
| **Related** | [Forecasting engine §12](../01-architecture/04-forecasting-engine.md#12-compute-architecture) · [Security §4](../01-architecture/08-multi-tenancy-and-security.md#4-tenant-isolation) |

## Context

ADR-0007 pooled small tenants on a shared, long-running Ray cluster with per-job quotas. Ray's own security guidance says jobs in a shared cluster are not isolated from each other: they share processes, the object store and the cluster's credentials. Isolation must be enforced outside Ray, by running separate clusters. Forecast jobs read every sales record of a tenant, so mixing tenants in one cluster would rely on our own code never mixing them.

## Decision

- **One tenant per isolated job environment.** No Ray cluster ever holds data of two tenants.
- For the MVP, **one ephemeral Ray cluster per run** (KubeRay `RayJob`), in its own namespace `ml-run-{run_id}` with a default-deny NetworkPolicy, deleted at the end of the run.
- **Run-scoped credentials:** the starting activity assumes the ML role with a session policy that allows reading the run's input snapshot, writing only the run's output prefix, and using only the tenant's KMS key. ML jobs have no database access; a worker activity loads outputs into ClickHouse.
- The same rule applies to inventory simulation and scenario runs.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Shared cluster with per-job quotas (ADR-0007) | No isolation between jobs, as stated by Ray's own guidance |
| Warm cluster per tenant | Isolated, but idle cost for weekly runs. Kept as the fallback if start-up time becomes a problem (for example daily demand sensing). |
| Kubernetes Jobs without Ray | Isolated, but we would rebuild partitioning, retries and actor-based model serving |

## Consequences

- Positive: tenant isolation by construction at the compute layer; exact per-run cost attribution; a compromised or buggy run can only see one run's inputs.
- Negative: one to three minutes of cluster start-up per run (mitigated by small images and pre-cached images on the ML node pool); more Kubernetes objects to manage per run; credentials must be refreshed for runs longer than the session limit.
