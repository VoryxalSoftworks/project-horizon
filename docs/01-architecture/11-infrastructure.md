# 11 · Infrastructure

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-30 |
| **Related** | [ADR-0010](../02-adr/0010-aws-sa-east-1-primary-region.md) · [ADR-0017](../02-adr/0017-zero-cost-sandbox-on-a-portable-platform-contract.md) · [Hosting substrates and the sandbox](13-hosting-substrates-and-sandbox.md) · [Observability & reliability](12-observability-and-reliability.md) · [Development workflow](../03-engineering/development-workflow.md) |

---

## 1. Cloud and regions

- **AWS**, primary region **sa-east-1 (São Paulo)** for data residency and latency to Brazilian users ([ADR-0010](../02-adr/0010-aws-sa-east-1-primary-region.md)).
- **Disaster-recovery region: us-east-1**, for encrypted backups only (no customer workload). The cross-border transfer of encrypted backups is disclosed in the DPA. Customers who refuse it can opt out, in which case their backups stay in sa-east-1 across multiple AZs only.
- A second **serving** region (us-east-1 for North America) is planned in Phase 3 as a separate *cell* (see §6), not as an active-active stretch.
- The first hosted environment, **`sandbox`**, runs at zero cost on OCI Always Free in São Paulo, on the `oci-compact` substrate. Everything in this document describes the `aws-managed` substrate. Both implement the same platform contract ([hosting substrates](13-hosting-substrates-and-sandbox.md), [ADR-0017](../02-adr/0017-zero-cost-sandbox-on-a-portable-platform-contract.md)).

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
| ClickHouse | Altinity operator, 3 replicas (1 shard), ClickHouse Keeper × 3; replicated tables (`HORIZON_CH_CLUSTER`, settings in [13 §3.1](13-hosting-substrates-and-sandbox.md#31-clickhouse-settings)) | 3 × r7g.2xlarge-class, gp3 1 TB each |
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

| Environment | Substrate | Purpose | Data | Scale |
|---|---|---|---|---|
| `local` | Docker Compose | Developer machines | Synthetic | Postgres, ClickHouse, Redis, MinIO, Temporal dev server, Keycloak |
| `preview` | `kind` in CI (later: ephemeral namespace in the dev cluster) | One per pull request | Synthetic seed | Minimal; destroyed with the run |
| `sandbox` | `oci-compact` (OCI Always Free) | First hosted environment: every merge to `main`, demos | Synthetic + public benchmark data only | 4 OCPU / 24 GB, US$ 0 ([sizing](13-hosting-substrates-and-sandbox.md#5-sandbox-sizing)) |
| `dev` | `aws-managed` | Integration of `main` after `sandbox` | Synthetic + anonymised fixtures | Small |
| `staging` | `aws-managed` | Release candidate, load tests, pen tests | Anonymised copies of design-partner data, with written consent | ~25 % of production |
| `production` | `aws-managed` | Customers | Real | Full |

**`preview` in CI** (the `preview` job, #152). The job builds the api, worker, web and admin console images (`infra/docker/worker.Dockerfile`: the API's dependencies plus the `ml` and `foundation` groups; the job checks that the image can load the pretrained model, which no run there has), deploys them with the release chart (`infra/helm/horizon`, below) to a `kind` cluster, which runs the migration Job first, and runs the smoke checks. Then it runs the forecasting workflow through the deployed API as a signed-in planner: upload of a synthetic ERP extract, ingestion into a snapshot, a forecast run with its backtest, the holdout report, an export and its download (`backend/tests/migrations/workflow.py`). A failed step fails the job with the step's name and the IDs of the upload, batch, snapshot and run, and the job prints the API's and the workers' logs. After the browsers, it schedules the same scope for the next minute and stops one of the two schedulers; at the end of the job, the run has started at its time (`backend/tests/migrations/scheduled_start.py`, #279). Every queue with a worker of its own finishes a workflow too (`backend/tests/migrations/queues.py`, #510): a member is invited, the run's event is handed on, mailed and sent to a webhook that does not exist, and the tenant's daily usage and audit are made due. The job also checks that the webhooks worker's network policy holds, and at its end stops the audit and projection workers as a deploy does, and upgrades the release again. Right after the workflow, a browser takes the same path through the web app (`apps/web/e2e`, #87), at `http://127.0.0.1:5173`: a small nginx in the cluster stands in for the environment's gateway (`infra/environments/preview/edge.yaml`). At the same time a second browser, with a virtual security key, signs in to the internal admin console and changes a tenant's plan (`apps/console/e2e`, #548), through a port-forward to the console's own images, as a person reaches it ([runbook](../04-operations/admin-console.md)). It also asks for a new tenant there and sees the deployed provisioner make it active; the job then finds that tenant in every store, and a member of it signs in to the API (`backend/tests/migrations/console_tenant.py`, #589). A third browser goes through the supplier portal with the keyboard alone (`apps/portal/e2e`, #611), from the checkout, since no image has it. Before that, the job checks that no other image contains the console, that its service refuses another process's credentials, that no other pod and no path of the public entry reaches it, and that it does not reach the cache (#571). The backing services are the local stack's containers, joined to the cluster's network under their service names, with the local stack's synthetic credentials (`infra/scripts/preview-workflow.sh`); they are removed when the job ends. The images, their checks, the cluster and the services are prepared at once (`infra/scripts/preview-images.sh`, #609): each image is checked and loaded as soon as it is built, as a stream and without a file in between, and a part that fails or hangs fails the job with its log. Checks that mostly wait run beside others (`infra/scripts/preview-workflow.sh`): those of the network policies, the invitation of a member beside the workflow, and the browsers of the admin console and of the supplier portal beside the first one. Each still fails its step, by name. [What makes an image large or slow](../03-engineering/development-workflow.md#what-makes-an-image-large-or-slow) says what a new dependency costs. The job starts with the others: it does not wait for `backend`, so a pull request whose unit tests fail pays for a preview too, and every other one ends minutes sooner.

Production data is **never** copied to lower environments unless anonymised by the approved pipeline and approved by the customer, and never to `sandbox` at all. AWS environments are provisioned when a [graduation trigger](13-hosting-substrates-and-sandbox.md#7-graduation-from-sandbox-to-aws) fires.

## 5. Infrastructure as code and delivery

- **Terraform** (modules in `infra/terraform`, one module per substrate) for OCI and AWS accounts, networking, EKS, data services, IAM, KMS. State in S3 with DynamoDB locking in `shared-services`. `terraform plan` on every pull request, `apply` through CI with manual approval for staging and production.
- **Argo CD** (GitOps) for everything inside Kubernetes. Helm charts in `infra/helm`, environment values in `infra/environments/{env}`. Until Argo CD, `_deploy.yml` runs `helm upgrade` itself.
- **One release per environment**, the `horizon` chart: the `api`, `worker` (a shared pod with one container for each of four Temporal task queues, and a Deployment for each other queue, [runbook](../04-operations/workers.md)) and `web` roles are its subcharts, and the `scheduler` ([ADR-0020](../02-adr/0020-scheduled-tenant-starts.md)) is a Deployment of its own with the api image. The internal admin console is a subchart too, off until an environment turns it on, with no `Service` ([runbook](../04-operations/admin-console.md)). So is the provisioner, which creates the tenants asked for there: a Deployment of its own with the api image ([runbook](../04-operations/provisioner.md)). So a single `helm upgrade --atomic` changes them together or rolls all of them back. Each environment has `horizon.values.yaml` (the environment, pull secrets, the migration Secret) and one values file per role. Runtime pods read their settings from their own Secret (`horizon-api`, `horizon-worker`, `horizon-worker-<name>` for each worker with credentials of its own, `horizon-scheduler`, `horizon-console`, `horizon-provisioner`, from External Secrets); no chart holds a secret.
- **Container images** built once per commit (multi-arch), signed with cosign, promoted between environments by digest (never rebuilt).
- Release flow: merge to `main` → deploy to `sandbox` → deploy to `dev` (once AWS delivery is enabled) → automated tests → promote to `staging` → smoke + load tests → manual approval → **progressive rollout to production** (Argo Rollouts canary: 10 % → 50 % → 100 % with automatic analysis on error rate and latency SLOs).
- Database migrations run as a pre-deploy Kubernetes Job: a `pre-install,pre-upgrade` hook of the `horizon` chart, with the api image of the same commit, that waits for the inserts which the stopped projection workers left running ([workers §4](../04-operations/workers.md#4-the-order-of-a-deploy)), runs `alembic upgrade head` and then the ClickHouse migrations as the migration role (`horizon_owner` and the ClickHouse DDL administrator, from the `horizon-migrations` Secret that no runtime pod mounts). A failed migration fails the upgrade before any pod changes. Migrations must be backward-compatible with the previous app version (expand / contract).

## 6. Scaling strategy: cells

A **cell** is a complete, independent copy of the production stack (EKS, Aurora, ClickHouse, Redis, Temporal namespace, S3 buckets). Tenants are assigned to a cell at creation.

- Phase 1 to 2: one cell (`sa1-a`).
- Add a cell when any of these is reached: ~150 tenants, ClickHouse > 70 % of disk or CPU at peak, Aurora > 60 % CPU at peak, or a new region is needed.
- A thin **global control plane** (tenant directory, routing, billing aggregation) maps a tenant to its cell. The web app discovers the cell API URL at login.
- Cells limit the blast radius of incidents and bad deploys (rollouts go cell by cell) and make dedicated deployments a special case of "a cell with one tenant".

## 7. Cost model

`sandbox` costs US$ 0 and is excluded below ([guardrails](13-hosting-substrates-and-sandbox.md#6-zero-cost-guardrails)). Estimates for the **first production cell** in sa-east-1, on-demand list prices with modest commitments (savings plans) in year 1, in US$ per month. sa-east-1 is typically 30 to 50 % more expensive than us-east-1; these numbers account for that. Validate against the AWS pricing calculator before budgeting.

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
