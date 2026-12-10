# 11 · Infrastructure

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-09 |
| **Related** | [ADR-0010](../02-adr/0010-aws-sa-east-1-primary-region.md) · [Observability & reliability](12-observability-and-reliability.md) · [Development workflow](../03-engineering/development-workflow.md) |

---

## 1. Cloud and regions

- **AWS**, primary region **sa-east-1 (São Paulo)** for data residency and latency to Brazilian users ([ADR-0010](../02-adr/0010-aws-sa-east-1-primary-region.md)).
- **Disaster-recovery region: us-east-1**, for encrypted backups only (no customer workload). The cross-border transfer of encrypted backups is disclosed in the DPA. Customers who refuse it can opt out, in which case their backups stay in sa-east-1 across multiple AZs only.
- A second **serving** region (us-east-1 for North America) is planned in Phase 3 as a separate *cell* (see §6), not as an active-active stretch.

## 2. AWS account structure

```mermaid
flowchart TB
    ORG["AWS Organization<br/>(SCPs, IAM Identity Center)"]
    ORG --> MGMT["management"]
    ORG --> SEC["security<br/>(GuardDuty, Security Hub,<br/>CloudTrail org trail, Config)"]
    ORG --> LOG["log-archive<br/>(immutable logs)"]
    ORG --> SH["shared-services<br/>(ECR, CI runners,<br/>Terraform state)"]
    ORG --> DEV["workload-dev"]
    ORG --> STG["workload-staging"]
    ORG --> PRD["workload-prod-sa1"]
    ORG --> SILO["workload-silo-{tenant}<br/>(Phase 3, enterprise)"]
```

- Service control policies deny actions outside approved regions and deny disabling CloudTrail, GuardDuty or S3 Block Public Access.
- Human access only through IAM Identity Center with MFA; no IAM users. Production access is break-glass, time-boxed and audited.

## 3. Production topology (sa-east-1)

```mermaid
flowchart TB
    subgraph VPC["VPC 10.20.0.0/16, 3 AZs"]
        subgraph Public["Public subnets"]
            ALB["ALB (users)"]
            ILB["Agent load balancer<br/>(mTLS)"]
            NAT["NAT gateways"]
        end
        subgraph PrivApp["Private app subnets"]
            subgraph EKS["EKS cluster"]
                NG1["system node group<br/>(on-demand, Graviton)"]
                NG2["app pool: api, worker, copilot,<br/>ingest-gateway (own namespace), Keycloak<br/>(Karpenter, on-demand + spot)"]
                NG3["ml pool: one Ray cluster per run<br/>(Karpenter, spot, no egress)"]
                NG4["clickhouse pool<br/>(on-demand, memory-optimised,<br/>dedicated)"]
            end
        end
        subgraph PrivData["Private data subnets"]
            AUR[("Aurora PostgreSQL<br/>writer + reader, Multi-AZ")]
            EC[("ElastiCache Redis<br/>Multi-AZ")]
        end
    end
    CF["CloudFront + WAF"] --> ALB
    AGT["Bridge Agents<br/>(customer networks)"] --> ILB
    EKS -. "PrivateLink" .-> TC["Temporal Cloud"]
    EKS -. "VPC endpoints" .-> S3[("S3, KMS, Secrets Manager, ECR")]
```

| Component | Service | Starting size (production; final ClickHouse and app sizes come from the [mixed-load benchmark](02-data-platform.md#45-workload-isolation)) |
|---|---|---|
| Kubernetes | EKS, latest supported minor, Karpenter, AWS Load Balancer Controller, External Secrets, cert-manager | — |
| `api` | Deployment, HPA on CPU and requests | 3 × (1 vCPU, 2 GiB) → max 20 |
| `ingest-gateway` | Deployment in its own namespace, HPA; behind the agent load balancer ([integrations §3.3](03-integrations.md#33-ingestion-gateway)) | 2 × (0.5 vCPU, 1 GiB) → max 10 |
| `worker` | Deployment, KEDA scaler on Temporal task-queue backlog | 2 → 30 |
| `copilot` | Deployment, HPA | 2 → 10 |
| Ray | KubeRay operator; one ephemeral `RayJob` cluster per forecast run, in its own namespace ([forecasting §12](04-forecasting-engine.md#12-compute-architecture)) | Spot; 0 → 400 vCPU across concurrent runs |
| ClickHouse | Altinity operator, 3 replicas (1 shard), ClickHouse Keeper × 3 | 3 × r7g.2xlarge-class, gp3 1 TB each |
| PostgreSQL | Aurora PostgreSQL 16 | r7g.large-class writer + reader |
| Redis | ElastiCache (Valkey / Redis OSS compatible) | 2 × cache.r7g.large-class |
| Workflows | **Temporal Cloud** (namespace per environment), via PrivateLink | Consumption-based |
| Object storage | S3 (lake, artifacts, exports, frontend) | — |
| Identity | Keycloak on EKS, backed by Aurora (separate database) | 2 replicas |
| CDN / WAF | CloudFront, AWS WAF | — |
| Email | Amazon SES | — |
| Secrets / keys | Secrets Manager, KMS (per-tenant CMKs) | — |

**Graviton (ARM)** instances are the default for app and data nodes (better price-performance). The ML pool is mixed ARM / x86, because some ML wheels and foundation-model kernels are faster on x86 with AVX-512.

## 4. Environments

| Environment | Purpose | Data | Scale |
|---|---|---|---|
| `local` | Developer machines | Synthetic | Docker Compose: Postgres, ClickHouse, Redis, MinIO, Temporal dev server, Keycloak |
| `preview` | One per pull request (ephemeral namespace in the dev cluster) | Synthetic seed | Minimal; destroyed on merge |
| `dev` | Integration of `main` | Synthetic + anonymised fixtures | Small |
| `staging` | Release candidate, load tests, pen tests | Anonymised copies of design-partner data, with written consent | ~25 % of production |
| `production` | Customers | Real | Full |

Production data is **never** copied to lower environments unless anonymised by the approved pipeline and approved by the customer.

## 5. Infrastructure as code and delivery

- **Terraform** (modules in `infra/terraform`) for AWS accounts, networking, EKS, data services, IAM, KMS. State in S3 with DynamoDB locking in `shared-services`. `terraform plan` on every pull request, `apply` through CI with manual approval for staging and production.
- **Argo CD** (GitOps) for everything inside Kubernetes. Helm charts in `infra/helm`, environment values in `infra/environments/{env}`.
- **Container images** built once per commit (multi-arch), signed with cosign, promoted between environments by digest (never rebuilt).
- Release flow: merge to `main` → deploy to `dev` → automated tests → promote to `staging` → smoke + load tests → manual approval → **progressive rollout to production** (Argo Rollouts canary: 10 % → 50 % → 100 % with automatic analysis on error rate and latency SLOs).
- Database migrations run as a pre-deploy Kubernetes Job; they must be backward-compatible with the previous app version (expand / contract).

## 6. Scaling strategy: cells

A **cell** is a complete, independent copy of the production stack (EKS, Aurora, ClickHouse, Redis, Temporal namespace, S3 buckets). Tenants are assigned to a cell at creation.

- Phase 1 to 2: one cell (`sa1-a`).
- Add a cell when any of these is reached: ~150 tenants, ClickHouse > 70 % of disk or CPU at peak, Aurora > 60 % CPU at peak, or a new region is needed.
- A thin **global control plane** (tenant directory, routing, billing aggregation) maps a tenant to its cell. The web app discovers the cell API URL at login.
- Cells limit the blast radius of incidents and bad deploys (rollouts go cell by cell) and make dedicated deployments a special case of "a cell with one tenant".

## 7. Cost model

Estimates for the **first production cell** in sa-east-1, on-demand list prices with modest commitments (savings plans) in year 1, in US$ per month. sa-east-1 is typically 30 to 50 % more expensive than us-east-1; these numbers account for that. Validate against the AWS pricing calculator before budgeting.

| Item | Phase 1 (≤ 10 tenants) | Phase 2 (~40 tenants) |
|---|---|---|
| EKS control planes (prod + staging + dev) | 220 | 220 |
| App nodes (api, worker, copilot, Keycloak, system) | 900 | 2,000 |
| ClickHouse nodes + storage | 1,300 | 2,600 |
| Aurora PostgreSQL | 700 | 1,400 |
| ElastiCache | 350 | 500 |
| ML spot compute (Ray) | 300 | 1,500 |
| Temporal Cloud | 200 | 600 |
| S3, CloudFront, data transfer, NAT | 400 | 1,000 |
| Observability (Grafana Cloud or self-hosted), Sentry | 400 | 900 |
| Security tooling (GuardDuty, WAF, Security Hub, KMS keys) | 300 | 600 |
| Staging + dev environments (scaled down) | 900 | 1,500 |
| **Total (approx.)** | **≈ 6,000** | **≈ 13,000** |
| LLM API costs (pass-through-ish, quota-controlled) | 100 | 1,500 |

At Phase 2 scale (~40 tenants at a blended ~US$ 3,000 MRR each ≈ US$ 120 k MRR), infrastructure + LLM is ≈ 12 % of revenue, on track for the ≥ 75 % gross-margin target once support and onboarding costs are included. The largest levers are ClickHouse sizing, ML spot usage, and reducing staging footprint outside working hours (scheduled scale-down).

### 7.1 FinOps practices

- Cost allocation tags: `env`, `cell`, `component`, and `tenant` (on ML jobs and per-tenant resources).
- **Per-tenant cost report** monthly: ML compute (from Ray job tags), storage (S3 prefix size), ClickHouse share (rows and bytes per tenant from system tables), LLM tokens. Used for pricing decisions and to detect outliers.
- Budgets and anomaly alerts per account.
