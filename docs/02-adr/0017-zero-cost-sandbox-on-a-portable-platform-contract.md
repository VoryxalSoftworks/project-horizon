# ADR-0017: Make a zero-cost `sandbox` the first environment, built on a portable platform contract

| | |
|---|---|
| **Status** | Accepted. Amends [ADR-0010](0010-aws-sa-east-1-primary-region.md) for the `sandbox` environment only |
| **Date** | 2026-12-10 |
| **Deciders** | Horizon maintainers |
| **Related** | [Hosting substrates and the sandbox](../01-architecture/13-hosting-substrates-and-sandbox.md) · [Infrastructure](../01-architecture/11-infrastructure.md) · [ADR-0015](0015-isolated-forecast-compute-per-run.md) · [ADR-0016](0016-tenant-context-and-least-privilege-credentials.md) |

## Context

Horizon needs a shared, always-on environment now: somewhere `main` is deployed on every merge, the team demos the product, and integrations run against real infrastructure rather than a laptop. The AWS design ([ADR-0010](0010-aws-sa-east-1-primary-region.md), [infrastructure §7](../01-architecture/11-infrastructure.md#7-cost-model)) costs roughly US$ 300–450 per month for `dev` and `staging` alone, before any workload, and the company has no revenue yet. Three constraints shape the decision:

1. **It must cost nothing**, by policy and not by hope: a misconfiguration must not be able to run up a bill.
2. **It must not be a throwaway.** Whatever runs there must be the same image, chart, gates and evidence as `dev`, `staging` and `production` later, so nothing is rewritten when money arrives.
3. **It must never hold customer data**, because a free environment has no SLA, no high availability and no contractual data-processing terms we would accept for customers.

## Decision

1. **Add a `sandbox` environment as the first rung** of the promotion chain: `local → preview → sandbox → dev → staging → production`. Every merge to `main` deploys to `sandbox`; `dev` only accepts a digest that is already healthy on `sandbox`. Until AWS is provisioned, `sandbox` is the only hosted environment.
2. **Define a platform contract** — the set of capabilities the application may depend on (Kubernetes, PostgreSQL 16, ClickHouse, S3 API, Redis protocol, Temporal API, OIDC, OTLP, Kubernetes Secrets) — and implement it with **hosting substrates**:
   - `aws-managed`: EKS, Aurora, S3, ElastiCache, Temporal Cloud, Secrets Manager ([infrastructure §3](../01-architecture/11-infrastructure.md#3-production-topology-sa-east-1)). Used by `dev`, `staging`, `production` and future cells.
   - `oci-compact`: one Kubernetes cluster that runs the data services itself (CloudNativePG, ClickHouse via the Altinity operator, Valkey, self-hosted Temporal, Keycloak, KubeRay). Used by `sandbox`.

   Application code depends only on the contract. Provider SDKs live only in adapters, and an import rule in CI enforces it.
3. **Run `oci-compact` for `sandbox` on Oracle Cloud Infrastructure Always Free, in São Paulo (`sa-saopaulo-1`)**:
   - an OKE Basic cluster, whose control plane is free;
   - two `VM.Standard.A1.Flex` worker nodes (2 OCPU and 12 GB each). Together they use exactly the free allowance of 4 OCPU and 24 GB.
   - two 50 GB persistent volumes and 100 GB of boot volumes, the full 200 GB of free block storage;
   - Object Storage through the S3-compatible API, OCI Vault software keys, and a Network Load Balancer;
   - observability through the Grafana Cloud free tier over OTLP.

   The same image runs on these arm64 nodes because the build already publishes amd64 and arm64.
4. **Zero cost is enforced in three layers**, so a mistake cannot run up a bill:
   - **Compartment quotas.** Only A1 cores up to 4, A1 memory up to 24 GB and block storage up to 200 GB can be created in the `horizon-sandbox` compartment.
   - **Budget alert.** A US$ 1 monthly budget alerts on any actual spend.
   - **Capacity budget.** Every workload's requests are written down and kept at or below 80 % of the nodes' allocatable capacity.

   The tenancy is upgraded to Pay As You Go, so Oracle's idle-reclamation policy for free-only accounts doesn't apply. The quotas keep spend at US$ 0.
5. **Data policy:** `sandbox` holds synthetic data and public benchmark datasets only. No customer, design-partner or personal data, ever. Demo tenants are synthetic.

## Alternatives considered

| Option | Pros | Cons | Why not chosen |
|---|---|---|---|
| Wait and start on AWS (`dev` on EKS) | One provider; no second substrate | ~US$ 300+/month from day one; EKS control plane is never free; AWS free offers are credit-based and expire | Spends money before there is a product to show |
| AWS free tier (small EC2 + k3s) | Same provider as production | Time-limited credits; free instances (≈1–2 GB RAM) cannot run PostgreSQL, ClickHouse, Temporal and Keycloak together | Too small, and not free after the credit period |
| GCP Always Free | Generous managed services | One `e2-micro` (1 GB) in US regions only | Too small; data outside Brazil |
| Free PaaS tiers stitched together (managed Postgres, app host, Redis) | Fast to start | Five vendors, sleeping instances and cold starts, no ClickHouse, no Kubernetes; nothing carries over to the production design | Not the platform we will run; rework later |
| Self-hosted k3s on OCI A1 VMs (no OKE) | Full control; no OKE constraints | We operate the control plane, its upgrades and its certificates ourselves | OKE Basic gives a managed, conformant control plane at the same price (free) |
| Local only (Docker Compose, `kind`) | Already exists | No shared always-on URL, no real deploy path, nothing to demo | Kept for development; does not replace a hosted environment |

## Consequences

- **Positive:**
  - A hosted environment at US$ 0/month, deployed on every merge, with the same image digest, Helm chart, deployment gate and completion evidence as every later environment.
  - Data residency stays in Brazil.
  - The platform contract makes a new substrate a Terraform module plus values files, never an application change. Examples: an Azure dedicated cell ([ADR-0010](0010-aws-sa-east-1-primary-region.md) keeps that option open) or a customer-hosted deployment.
- **Negative:**
  - Two substrates to keep working. CI validates both, and the chart is shared, so the cost is mostly in Terraform.
  - `sandbox` has no high availability and no SLO. Recovery is a rebuild from code plus restore from the daily backup (RPO 24 h, RTO a few hours).
  - Capacity is tight: forecast runs are serialised (one `RayJob` at a time, still one tenant per cluster as [ADR-0015](0015-isolated-forecast-compute-per-run.md) requires), and series per run are capped.
  - **Accepted security debt:** OKE Basic has no workload identity, and OCI has no direct GitHub OIDC trust like AWS IAM. So:
    - CI authenticates with one API signing key per GitHub environment, each for a dedicated user scoped to the sandbox compartment, stored as an environment secret and rotated every 90 days.
    - In-cluster components authenticate to OCI Vault with the node pool's instance principal, limited to reading secrets in that compartment.
  - Free-tier terms can change. Mitigations: the sandbox is rebuildable from code in under an hour, and nothing in the application depends on OCI.
- **Follow-ups:**
  - Replace the CI API keys with OCI token exchange for GitHub's OIDC tokens (tracked in the backlog).
  - Watch the graduation triggers in [Hosting substrates §7](../01-architecture/13-hosting-substrates-and-sandbox.md#7-graduation-from-sandbox-to-aws). The first design-partner dataset, or Phase 0's exit criterion "in staging", means provisioning AWS `dev` and `staging`.
  - Revisit this ADR if OCI changes the Always Free terms, or if the capacity budget is exceeded for two consecutive weeks.
