# ADR-0010: AWS with sa-east-1 as primary region

| | |
|---|---|
| **Status** | Accepted. Amended by [ADR-0017](0017-zero-cost-sandbox-on-a-portable-platform-contract.md): the zero-cost `sandbox` environment runs on OCI Always Free (São Paulo) |
| **Date** | 2026-12-09 |
| **Related** | [Infrastructure](../01-architecture/11-infrastructure.md) · [Security §8](../01-architecture/08-multi-tenancy-and-security.md#8-lgpd-and-privacy) |

## Context

Our first market is Brazil. Buyers (especially IT and legal) often require data to be stored in Brazil. LGPD allows international transfer under conditions, but in-country storage removes a sales objection. We need managed Kubernetes, PostgreSQL, object storage, KMS, and a private connection to Temporal Cloud in-region.

## Decision

Use **AWS**, with **sa-east-1 (São Paulo)** as the primary region for all customer data and workloads, and **us-east-1** only for encrypted DR backups (customers can opt out). New regions are added as independent cells.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Azure Brazil South | Strong with Microsoft-centric customers (Teams integration); comparable services. AWS chosen for team experience, Karpenter / EKS ecosystem and Temporal Cloud PrivateLink availability. Azure remains an option for dedicated cells if a large customer requires it. |
| GCP southamerica-east1 | Good data services; smaller local enterprise footprint and team familiarity |
| Cheaper US region with data in Brazil only | Splitting compute and data across regions adds latency and complexity, and weakens the residency claim |

## Consequences

- Positive: residency story for Brazilian buyers; low latency to users.
- Negative: sa-east-1 prices are higher than in US regions (reflected in the [cost model](../01-architecture/11-infrastructure.md#7-cost-model)); some newer instance types arrive later in sa-east-1.
