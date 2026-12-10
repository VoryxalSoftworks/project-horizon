# ADR-0007: Ray on Kubernetes for distributed ML compute

| | |
|---|---|
| **Status** | Accepted. Amended by [ADR-0015](0015-isolated-forecast-compute-per-run.md): no shared cluster across tenants |
| **Date** | 2026-12-09 |
| **Related** | [Forecasting engine §12](../01-architecture/04-forecasting-engine.md#12-compute-architecture) · [Infrastructure](../01-architecture/11-infrastructure.md) |

## Context

Forecast runs are embarrassingly parallel across series (local models) with a few heavier global training tasks (LightGBM, neural models). Runs range from 1 k to 2 M series. Compute must scale to hundreds of cores for minutes, then to zero, on cheap spot capacity, with per-tenant isolation and checkpointing.

## Decision

Use **Ray** on EKS via the **KubeRay** operator:

- ~~A shared, autoscaling Ray cluster for small tenants (with per-job quotas).~~ Replaced by one isolated cluster per run ([ADR-0015](0015-isolated-forecast-compute-per-run.md)).
- Ephemeral `RayJob` clusters for large runs, sized from the series count.
- Worker nodes on **spot** instances provisioned by Karpenter, in a node pool with no internet egress.
- Temporal activities submit and monitor Ray jobs; partitions are idempotent and checkpointed to S3.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Spark (EMR / Databricks) | JVM overhead; Python UDF serialisation costs; heavier platform for our data sizes |
| Dask | Viable; Ray has stronger support for actor-based model serving (foundation models), better scheduling of heterogeneous tasks, and KubeRay |
| AWS Batch / plain Kubernetes Jobs | Good for coarse jobs; we would hand-build partitioning, data passing and retries |
| Single big machine per run (multiprocessing) | Simple and surprisingly strong up to ~100 k series; does not scale to the design limit. Kept as the **local / test execution mode** of the same code. |

## Consequences

- Positive: same Python code from laptop to cluster; elastic, spot-friendly; foundation-model inference as Ray actors.
- Negative: KubeRay and Ray upgrades are operational work; debugging distributed failures needs good tracing (OpenTelemetry in Ray tasks).
