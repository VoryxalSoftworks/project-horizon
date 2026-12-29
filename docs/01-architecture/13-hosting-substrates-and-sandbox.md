# 13 · Hosting substrates and the `sandbox` environment

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-19 |
| **Related** | [ADR-0017](../02-adr/0017-zero-cost-sandbox-on-a-portable-platform-contract.md) · [Infrastructure](11-infrastructure.md) · [Observability & reliability](12-observability-and-reliability.md) · [Work management §5](../03-engineering/work-management.md#5-dependencies-and-completion-evidence) · [`infra/terraform`](../../infra/terraform/README.md) |

---

## 1. Purpose

Horizon's first hosted environment, `sandbox`, runs at **US$ 0 per month** on Oracle Cloud Infrastructure (OCI) Always Free. It is not a prototype: it runs the same image digest, Helm chart, deployment gate and completion evidence as `dev`, `staging` and `production`. When the company can pay for AWS, environments are added above it, and nothing is rewritten.

Three principles make that possible:

1. **The application depends on a platform contract, not on a cloud** (§3). Each provider is an interchangeable *substrate* behind the contract.
2. **Zero cost is enforced by policy** (quotas and a budget alert), not by people remembering limits (§6).
3. **Every environment has an explicit data class.** `sandbox` holds synthetic and public data only (§8.4).

## 2. Environment ladder

```mermaid
flowchart LR
    L["local<br/>Docker Compose"] --> P["preview<br/>kind in CI, per PR"]
    P --> S["sandbox<br/>oci-compact · US$ 0"]
    S --> D["dev<br/>aws-managed"]
    D --> ST["staging<br/>aws-managed"]
    ST --> PR["production<br/>aws-managed, per cell"]
    classDef free fill:#e8f5e9,stroke:#2e7d32
    class L,P,S free
```

| Environment | Substrate | Deployed when | Promotion rule | Data class | Availability |
|---|---|---|---|---|---|
| `local` | Docker Compose | By the developer | — | Synthetic | — |
| `preview` | `kind` in the CI runner | Every pull request | — | Synthetic seed | Ephemeral |
| **`sandbox`** | **`oci-compact`** (OCI Always Free) | **Every merge to `main`** | Gate items `gate:deploy-sandbox` done | **Synthetic + public benchmark data** | Best effort, no SLO |
| `dev` | `aws-managed` | Every merge to `main`, once AWS delivery is enabled | Same digest already healthy on `sandbox` | Synthetic + anonymised fixtures | Best effort |
| `staging` | `aws-managed` | After `dev` | Same digest already healthy on `dev` | Anonymised design-partner data, with consent | Business hours |
| `production` | `aws-managed` | Release tag `v*`, maintainers only | Same digest already healthy on `staging` | Real customer data | 99.9 % ([observability §1](12-observability-and-reliability.md#1-service-level-objectives)) |

AWS delivery is switched on with one repository variable, `HORIZON_AWS_DELIVERY=enabled`, set by an org admin once `dev` and `staging` are provisioned. Until then, merges deploy to `sandbox` only, and the deploy workflow stays green instead of failing on environments that do not exist yet.

## 3. Platform contract

The contract is the full list of what Horizon's code and charts may assume about where they run. Application code talks to these interfaces only. Provider SDKs (`boto3`, `oci`) are allowed only in adapter modules under `horizon.core.platform`, and an `import-linter` contract in CI rejects them anywhere else.

| Capability | Contract (what the code uses) | `aws-managed` | `oci-compact` |
|---|---|---|---|
| Compute | Kubernetes ≥ 1.31 (CNCF-conformant), images for `linux/amd64` and `linux/arm64` | EKS + Karpenter (Graviton default) | OKE **Basic** cluster, `VM.Standard.A1.Flex` nodes (arm64) |
| Images | OCI image pinned by digest, built once per commit | GHCR, mirrored to ECR by digest | GHCR |
| Ingress | Kubernetes Gateway API, HTTPS | ALB + CloudFront + WAF | OCI Network Load Balancer → Envoy Gateway, cert-manager (Let's Encrypt) |
| System of record | PostgreSQL 16 wire protocol, RLS, separate migration and runtime roles ([ADR-0016](../02-adr/0016-tenant-context-and-least-privilege-credentials.md)) | Aurora PostgreSQL | CloudNativePG, one instance |
| Analytics | ClickHouse 24+, managed by the Altinity operator | 3 replicas + Keeper | 1 replica |
| Cache | Redis protocol | ElastiCache (Valkey) | Valkey, one pod, no persistence |
| Object storage | S3 API (lake, artifacts, exports, backups) | S3 | OCI Object Storage, S3-compatible endpoint |
| Encryption of the lake | Chosen by `HORIZON_KEY_SERVICE`, with no setting of its own: `aws-kms` names the tenant's key on every write under `tenant={id}/`; any other value names none, and the store encrypts as its bucket does by default ([08 §6](08-multi-tenancy-and-security.md#6-encryption-and-key-management)) | SSE-KMS, per-tenant keys | The bucket's encryption, no key per tenant. The local stack (MinIO) is the same |
| Workflows | Temporal gRPC API, one namespace per environment, `TenantId` search attribute (Keyword) registered on each; `HORIZON_TEMPORAL_*` settings | Temporal Cloud, `<namespace>.<account>.tmprl.cloud:7233`, mTLS (certificate and key from External Secrets) | Temporal (Helm chart) on the CloudNativePG instance, `temporal-frontend.temporal.svc:7233`, namespace `horizon-sandbox`, in-cluster without TLS |
| ML compute | KubeRay: one `RayJob` cluster per forecast run, one tenant per cluster ([ADR-0015](../02-adr/0015-isolated-forecast-compute-per-run.md)) | Karpenter spot pool, many concurrent runs | One run at a time |
| Identity | OIDC (Keycloak) | Keycloak, 2 replicas | Keycloak, 1 replica |
| Secrets | Kubernetes Secrets synced by External Secrets Operator | AWS Secrets Manager | OCI Vault |
| Envelope encryption | `KeyService` port in `horizon.core.platform` (`HORIZON_KEY_SERVICE`) | AWS KMS, per-tenant keys (`aws-kms`) | OCI Vault software keys, per-environment key (adapter: [#166](https://github.com/VoryxalSoftworks/project-horizon/issues/166)) |
| Email | SMTP | Amazon SES | Mailpit sink (nothing leaves the cluster) |
| Telemetry | OTLP | Grafana Cloud or self-hosted | Grafana Cloud free tier |
| CI identity | Short-lived where possible | GitHub OIDC → one IAM role per GitHub environment | One API signing key per GitHub environment (§8.1) |

Adding a substrate, such as an Azure dedicated cell or a customer-hosted deployment, means writing a Terraform module that satisfies this table plus a values file. It never means an application change.

### 3.1 ClickHouse settings

What the projections ([02 §4](02-data-platform.md#4-serving-store-clickhouse)) need of each environment:

| Setting | `local`, CI | `oci-compact` (sandbox) | `aws-managed` (staging, production) |
|---|---|---|---|
| `HORIZON_CH_URL` | `http://127.0.0.1:8123` | `https://clickhouse.<namespace>.svc:8443`, TLS from cert-manager | `https://` endpoint of the Altinity installation, TLS |
| `HORIZON_CH_DATABASE` | `horizon` (tests: a throwaway database each) | `horizon` | `horizon` |
| `HORIZON_CH_CLUSTER` | unset: single-node tables | unset: one replica | the installation's cluster name (`remote_servers`): replicated tables over 3 replicas and Keeper |
| Tenant key service (`HORIZON_KEY_SERVICE`, `HORIZON_CH_KEY`) | `local` | OCI Vault key ([#166](https://github.com/VoryxalSoftworks/project-horizon/issues/166)) | AWS KMS HMAC key |
| Tenant keys (`HORIZON_TENANT_KEY_PATTERN`, 08 §6) | names only | none yet: tenants are created without a key and run no workflow; then one key per environment, and creating a tenant again completes it ([#166](https://github.com/VoryxalSoftworks/project-horizon/issues/166)) | one KMS key per tenant, made with the tenant; the operator job also needs `HORIZON_TENANT_KEY_POLICY` |
| `HORIZON_CH_PASSWORD_VERSION` | `1` | raised for a rotation, then `admin clickhouse-identities` twice (08 §4.2) | same |
| `HORIZON_SERIES_BY_CODE` | on | on; a cell that already has plans is deployed once with it off ([02 §4.3](02-data-platform.md#43-grid-query-pattern)) | same |
| `HORIZON_CH_ADMIN_*` | the compose administrator | migration and operator jobs only; runtimes refuse it | same |
| `HORIZON_CH_PROVISIONER_PASSWORD` | a synthetic value | the provisioner, and the migration job, which makes its user ([runbook](../04-operations/provisioner.md)); every other runtime refuses it | same |

Server settings the loads and retention rely on, in the installation's configuration:

- **Insert deduplication**, which makes a retried load insert nothing twice: single-node tables carry `non_replicated_deduplication_window = 10000`; on a cluster, `merge_tree.replicated_deduplication_window` must be at least 10,000.
- **Lightweight deletes** (on by default from ClickHouse 23.3), used by retention.
- **Settings profiles**, created by the migrations; on a cluster, user directories in replicated access storage (`user_directories.replicated`), so a user, role or row policy made on one node exists on all.

## 4. Substrates

### 4.1 `aws-managed`

Described in [infrastructure §3](11-infrastructure.md#3-production-topology-sa-east-1). Managed data services, multiple AZs, Karpenter, the security account structure, and cells for scale.

### 4.2 `oci-compact`

One Kubernetes cluster that runs the data services itself, through operators. The production design uses the same operators where it can: Altinity for ClickHouse, KubeRay, External Secrets and cert-manager. Configuration and runbooks therefore transfer. The two substrates differ in replica counts and in which services are managed, not in tooling.

```mermaid
flowchart TB
    U["Users (browser)"] -->|HTTPS| NLB["OCI Network Load Balancer<br/>(Always Free)"]
    GH["GitHub Actions<br/>(deploy job, environment: sandbox)"] -->|"kubectl / helm<br/>(OCI API key → OKE token)"| API
    subgraph OCI["OCI tenancy, home region sa-saopaulo-1 · compartment horizon-sandbox"]
        subgraph VCN["VCN 10.30.0.0/16"]
            API["OKE Basic control plane<br/>public endpoint (free)"]
            NLB
            subgraph Nodes["Private node subnet · 2 × A1.Flex (2 OCPU, 12 GB)"]
                GW["Envoy Gateway<br/>+ cert-manager"]
                APP["api · worker · web · ingest-gateway · copilot"]
                KC["Keycloak"]
                TMP["Temporal"]
                PG[("CloudNativePG<br/>50 GB PV")]
                CH[("ClickHouse<br/>50 GB PV")]
                VK["Valkey"]
                RAY["RayJob (one at a time)"]
                ESO["External Secrets · OTel collector"]
            end
        end
        OS[("Object Storage<br/>lake · backups (S3 API)")]
        VAULT["OCI Vault<br/>(software keys, secrets)"]
        NAT["NAT + service gateways"]
    end
    NLB --> GW --> APP
    APP --> PG & CH & VK & TMP & KC
    TMP --> PG
    KC --> PG
    APP --> RAY
    PG -. "WAL + daily base backup" .-> OS
    CH -. "daily backup" .-> OS
    ESO -. "instance principal" .-> VAULT
    ESO -. OTLP .-> GC["Grafana Cloud (free tier)"]
    Nodes --> NAT
```

## 5. Sandbox sizing

### 5.1 Capacity budget

The nodes provide 4 OCPU (4 vCPU on Ampere, which has no SMT) and 24 GB. About 3.6 vCPU and 21 GiB of that is allocatable. **Requests may total at most 80 % of allocatable** (2.88 vCPU, 16.8 GiB), so that rollouts (surge pods) and a forecast run fit at the same time. The values files in `infra/environments/sandbox/` must stay within this table. A change that grows it needs a reviewer from `cloud-devops`.

| Workload | Replicas | CPU request | Memory request | Notes |
|---|---|---|---|---|
| OKE add-ons (CoreDNS, flannel, kube-proxy, CSI) | — | 0.25 | 0.6 GiB | Managed by OKE |
| Envoy Gateway (controller + proxy) | 1 | 0.10 | 0.3 GiB | |
| cert-manager, External Secrets, CloudNativePG, Altinity and KubeRay operators | 1 each | 0.15 | 0.8 GiB | |
| OpenTelemetry collector | 1 | 0.10 | 0.3 GiB | Exports to Grafana Cloud |
| PostgreSQL (databases `horizon`, `keycloak`, `temporal`) | 1 | 0.30 | 1.5 GiB | |
| ClickHouse | 1 | 0.50 | 4.0 GiB | `max_server_memory_usage_to_ram_ratio` 0.8 |
| Valkey | 1 | 0.05 | 0.25 GiB | Cache only |
| Temporal (frontend, history, matching, worker) | 1 each | 0.30 | 1.25 GiB | |
| Keycloak | 1 | 0.20 | 1.0 GiB | |
| Horizon `api`, `worker`, `web`, `scheduler`, `ingest-gateway`, `copilot` | 1 each | 0.40 | 2.8 GiB | Today 0.40 vCPU and 2.78 GiB: api 0.10 + eleven worker queues (the shared pod's four and `projection` at 0.04, the other six at 0.01) + web 0.01 + scheduler 2 × 0.015 vCPU (two replicas, so that one can be lost). **The row and the table are full**: the gateway and the copilot are not deployed, and need room from another row. So does the internal admin console (0.025 vCPU, 0.22 GiB), which is off here until then. `tools/tests/test_helm_values.py` keeps the chart within this row and the rows within the total. The migration Job (0.10, 0.25 GiB, minutes per deploy) and rollout surge pods use the 20 % headroom; a worker with a pod of its own has no surge pod |
| Forecast run: `RayJob` head + 1 worker | 0–1 run | 0.50 | 4.0 GiB | Serialised by Temporal (§5.3) |
| **Total** | | **2.85** | **16.8 GiB** | ≤ 80 % of allocatable |

### 5.2 Storage budget

OCI block volumes have a 50 GB minimum, and the free allowance is 200 GB in total, boot volumes included. That fixes the layout: **two persistent volumes, no more.**

| Volume | Size | Holds |
|---|---|---|
| Boot volumes, 2 nodes | 2 × 50 GB | OS, container image cache |
| `pg-data` | 50 GB | CloudNativePG: all three databases |
| `clickhouse-data` | 50 GB | ClickHouse |
| **Total** | **200 GB** | = free allowance (quota-enforced) |

Valkey, Ray scratch space and Temporal have no volumes of their own: they use the PostgreSQL instance or ephemeral storage. Backups and lake data go to Object Storage. The free 20 GB there is enough for synthetic data, and backup retention is 14 days (CloudNativePG `retentionPolicy`, `clickhouse-backup` keep count).

### 5.3 Workload limits

These limits keep sandbox inside its budget without changing any behaviour of the code:
- **Forecast runs:** each run is capped at 5,000 series, and a tenant has one at a time. The one compute worker also takes one run at a time, whoever it is of. Tenant isolation per Ray cluster is unchanged.
- **Tenants:** at most 10 demo tenants.
- **Ingestion:** at most 50 MB per upload.

The caps are configuration values (`HORIZON_LIMITS_SERIES_PER_RUN`, `_RUN_CONCURRENCY`, `_TENANTS`, `_UPLOAD_MB`), and every environment has them; only the values differ. Each deployed environment sets them under `api.limits` in `infra/environments/<env>/api.values.yaml`, and the API refuses to start without them (roles that enforce no cap, such as the migration job, don't read them). The scheduler gets the same values from the same place, and refuses to start without them too. The `dev`, `staging` and `production` values are provisional until M1.0 provisions those environments.

Where the caps on forecast runs hold (#284):

| Cap | What it counts | Start through the API, or of the sample data | Scheduled start |
|---|---|---|---|
| `HORIZON_LIMITS_SERIES_PER_RUN` | Every series of the run's demand snapshot, from the count that PostgreSQL has of it (`ingestion.dq_readiness`) | Refused, `422 too_many_series` | The run is registered and fails with `too_many_series` before it computes, so whoever saved the schedule is told |
| `HORIZON_LIMITS_RUN_CONCURRENCY` | The tenant's runs that did not end, those that no worker registered yet included; never another tenant's | Refused, `409 run_limit_reached`; the sample's load asks again | Waits, and is looked at again every 15 minutes. When the schedule's next due time comes first it is given up, with `forecast_schedule.missed` in the audit log |

- The worker checks the series of every run again, with the cap that its start carried. It counts a snapshot that nobody counted, once.
- `run_concurrency` is per tenant. What an environment computes at once is its number of compute workers, one run each.
- `HORIZON_LIMITS_TENANTS` is not enforced yet.
- These caps protect the machines, and they block. The active series of a tenant's plan are another number, which never stops a forecast ([pricing §5](../00-product/pricing-and-packaging.md)).

## 6. Zero-cost guardrails

| Layer | Mechanism | Owner |
|---|---|---|
| Quota | Compartment quota policy on `horizon-sandbox`: only A1 cores ≤ 4, A1 memory ≤ 24 GB, block storage ≤ 200 GB. Any other shape fails at creation. | `infra/terraform/bootstrap/oci` |
| Budget | US$ 1 monthly budget on the compartment, alert to cloud-devops on **any** actual spend | `infra/terraform/bootstrap/oci` |
| Account | Tenancy upgraded to Pay As You Go: removes idle reclamation and free-tier capacity limits for Always Free resources. Spend stays at US$ 0 because of the quota. | Org admin, once |
| Capacity | The §5.1 budget, kept in the values files and reviewed through CODEOWNERS | cloud-devops |
| GitHub | Private packages and Actions minutes have Free-plan allowances. Old image versions are pruned (keep the last 20 `main` digests and every release). Multi-arch builds run only on merge, not on every PR push. | software-engineering |

Not free: a DNS name. `sandbox` is served at a subdomain of the company domain (`sandbox.<domain>`). If the company has no domain yet, that is the one purchase this environment needs.

## 7. Graduation from sandbox to AWS

`sandbox` is the first rung and stays useful after AWS exists: integration on every merge, demos, and a zero-cost recovery target for the delivery pipeline. AWS `dev` and `staging` are provisioned as soon as **any** of these triggers fires:

| Trigger | Why |
|---|---|
| A design partner shares data, even anonymised | That data class is allowed only in `staging` (§2) |
| Design-partner data is needed (milestone M1.0) | Real customer data is only allowed in `staging` and `production`, after the approved anonymisation pipeline ([roadmap §2](../00-product/roadmap.md#2-phases)) |
| Requests above the §5.1 budget for two consecutive weeks, or repeated OOM kills | The budget is the scale limit; beyond it the environment stops being free |
| A load, pen or mixed-load test is needed | Needs production-shaped topology ([data platform §4.5](02-data-platform.md#45-workload-isolation)) |
| A commitment that implies an SLO (pilot, trial with a deadline) | `sandbox` has none |

Graduating is a configuration change, not a migration:

1. Apply `infra/terraform/bootstrap/aws`. Then run `infra-dev` and `infra-staging`, completing work items `p0-aws-bootstrap`, `p0-infra-dev` and `p0-infra-staging`.
2. An org admin sets `HORIZON_AWS_DELIVERY=enabled`. From the next merge, the chain is `sandbox → dev → staging`, and promotion by digest is enforced by the gate.
3. Nothing moves out of `sandbox`, because nothing in it is real data. Synthetic seeds are recreated by the same seed job in each environment.

If spending is acceptable but AWS is premature, `oci-compact` can also grow in place by raising the quota and adding paid nodes. That is an explicit cost decision, recorded in an ADR, because it ends the zero-cost guarantee.

## 8. Security

`sandbox` follows the same controls as other environments where the substrate allows it. Gaps are listed here as accepted, tracked debt, so that nobody assumes otherwise.

### 8.1 CI identity

| GitHub environment | OCI identity | Can do | Credential |
|---|---|---|---|
| `sandbox` | User `horizon-gha-deploy-sandbox` | IAM `use clusters` in the compartment; Kubernetes RBAC `edit` in namespace `horizon` only | API signing key, environment secret `OCI_API_PRIVATE_KEY` |
| `infra-sandbox` | User `horizon-gha-infra-sandbox` | `manage all-resources` in compartment `horizon-sandbox` only | API signing key, environment secret `OCI_API_PRIVATE_KEY` |

- Key pairs are generated by the admin on their machine. Terraform only ever sees the **public** key, so private keys are never in Terraform state.
- Both environments are restricted to `main` by branch policy, so a pull-request branch cannot obtain either key.
- Keys rotate every 90 days.
- **Debt:** the target is OCI token exchange for GitHub's OIDC tokens, which removes stored keys. That is backlog item `p1-sandbox-oidc`.

### 8.2 Network

- Nodes sit in a private subnet with egress through a NAT gateway.
- Users reach the cluster only through the Network Load Balancer, which accepts ports 80 and 443 and forwards them to Envoy Gateway. Port 80 only redirects to HTTPS.
- The OKE API endpoint is public, the same posture as the EKS public endpoint in `dev`. Anonymous access is disabled and every call needs an OCI-signed token. `api_allowed_cidrs` can narrow it.
- **Debt:** no NetworkPolicy has an effect here. OKE's flannel plugin does not enforce them, and Calico beside it does not fit the budget of §5.1. The charts install the policies of the workers, and the admin console's, all the same. What a worker connects to is limited by its code only: the webhooks sender refuses private addresses itself ([08 §9.2](08-multi-tenancy-and-security.md#92-webhooks)). This is acceptable because sandbox holds synthetic data only.

### 8.3 Secrets and keys

- Application secrets live in OCI Vault and reach pods through External Secrets. The `ExternalSecret` objects are identical across substrates; only the `SecretStore` differs.
- OKE Basic has no workload identity, so External Secrets uses the node pool's **instance principal**: a dynamic group limited to reading secret bundles in this compartment.
- **Debt:** any pod on those nodes could use that principal. This is acceptable because sandbox holds no sensitive data. In `aws-managed` each workload has its own IAM role.

### 8.4 Data

- **Allowed:** synthetic data generated by the seed job, and public benchmark datasets (for example M5).
- **Forbidden:** customer, design-partner or personal data, and production copies of any kind, anonymised or not.
- Demo tenants used in sales calls are synthetic.
- Grafana Cloud receives telemetry with tenant IDs but no business data. This holds for every environment ([observability §2](12-observability-and-reliability.md#2-telemetry)).

The rule appears in the [contributing guide](../../CONTRIBUTING.md) and in the work-item form for anything touching `sandbox`.

## 9. Delivery

The pipeline is the one in [development workflow §4](../03-engineering/development-workflow.md#4-releases). Only the step that connects to the cluster depends on the substrate:

1. **Build** once per merge, for `linux/amd64` and `linux/arm64`, then push to GHCR. Output: one digest.
2. **Gate `sandbox`.** workbot checks that every `gate:deploy-sandbox` item is done.
3. **Deploy `sandbox`.** The reusable deploy workflow runs with `substrate: oci-compact`. It writes an OCI CLI profile from the environment's variables and secret, then generates a kubeconfig for the OKE cluster with a short-lived token. After that it runs the same `helm upgrade --atomic` of the `horizon` chart (the migration Job, then every role) and the same `smoke.sh` as every environment.
4. **Gate and deploy `dev`.** Only if AWS delivery is enabled, and only if this commit has a successful deployment to `sandbox`. Then `staging` and `production` follow as before.

Infrastructure follows the same pattern: `infra-sandbox.yml` runs `terraform apply` for `envs/sandbox`. It then checks that the nodes are Ready and that the `horizon` namespace and the deploy user's role binding exist. A successful run is the completion evidence for `p0-infra-sandbox`.

## 10. Operations

| Concern | Approach |
|---|---|
| Backups | CloudNativePG: continuous WAL plus a daily base backup to Object Storage. ClickHouse: daily `clickhouse-backup`. 14-day retention. RPO 24 h. |
| Rebuild | `infra-sandbox` + deploy + seed job recreate the environment from nothing in under an hour (RTO). Restore from backup only when a demo tenant's state matters. |
| Upgrades | OKE minor upgrades follow the version used in `dev`. Node pools are replaced, not patched in place. |
| Monitoring | Grafana Cloud dashboards per runtime role. Alerts go to the cloud-devops channel only, never paging: sandbox has no on-call. |
| Free-tier changes | cloud-devops reviews OCI's Always Free terms quarterly. A change that ends free hosting triggers the ADR-0017 revisit. |
| Cost | Monthly check that the OCI invoice is US$ 0.00 and the budget alert never fired; recorded in the ops log. |

## 11. Limits and risks

| Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|
| A1 capacity unavailable in São Paulo when creating or replacing nodes | Medium | Sandbox down until capacity returns | Pay As You Go accounts get priority over free-only accounts. Retry automation in `infra-sandbox`. Nothing depends on sandbox being up. |
| OCI changes or ends Always Free | Low | Sandbox must move | Rebuild on another `oci-compact`-like host, or graduate to AWS (§7). No application change either way. |
| Capacity budget exceeded | Medium, as features land | OOM kills, failed rollouts | §5.1 is reviewed per PR. Exceeding it is a graduation trigger. |
| arm64-only incompatibility (an ML wheel without arm64 builds) | Low | Feature unavailable on sandbox | CI builds arm64 on every merge. The ML pool in AWS keeps x86 for such cases. |
| Stored CI keys leak | Low | Attacker controls the sandbox compartment (no real data, no spend possible beyond quota) | Environment-scoped secrets, branch policy, 90-day rotation, OIDC follow-up |
