# The workers

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-29 |
| **Related** | [Security §4.3](../01-architecture/08-multi-tenancy-and-security.md#43-database-roles-and-runtime-credentials) · [The scheduler](scheduler.md) · [Audit integrity](audit-integrity.md) · [Incident response](incident-response.md) |

---

## 1. What runs where

Each worker process (`python -m horizon.entrypoints.worker --task-queue <queue>`) serves one Temporal queue. Work that finds no worker waits in Temporal until its own time limit.

| Deployment | Queue | What it does |
|---|---|---|
| `horizon-worker`, one container each | `horizon-ingest`, `horizon-forecast`, `horizon-forecast-compute`, `horizon-forecast-export` | Uploads, forecast runs, exports |
| `horizon-worker-projection` | `horizon-projection-load` | Loads runs and plans for the grid, applies plan edits, retention |
| `horizon-worker-default` | `horizon-default` | Hands outbox events to notifications and webhooks; purges |
| `horizon-worker-billing` | `horizon-billing` | Daily usage, monthly invoices, and the ClickHouse users of a tenant asked for in the admin console ([the provisioner](provisioner.md)), and the keys to the numbers of a support access ([ADR-0034](../02-adr/0034-support-access-approved-by-the-tenant.md)) |
| `horizon-worker-audit` | `horizon-audit` | Seals and checks the audit log, daily |
| `horizon-worker-notifications` | `horizon-notifications` | Mail |
| `horizon-worker-webhooks` | `horizon-webhooks` | Requests to customers' addresses |
| `horizon-worker-identity` | `horizon-identity` | Member changes and invitations, the [daily comparison of members](members-sync.md), tenants' [own identity providers](customer-sso.md), and the access of the people their [directories provision](customer-provisioning.md) |

Two queues never share a process: a process has one database role, one set of credentials and one network policy.

## 2. The Secret of each worker

Before the first deploy to an environment, a person makes these in its secret store, each with its ExternalSecret. A missing one makes the deploy fail and roll back.

**In every one of them:**

| Variable | Value |
|---|---|
| `HORIZON_PG_HOST`, `HORIZON_PG_USER`, `HORIZON_PG_PASSWORD` | The role of the table below; also `HORIZON_PG_PORT` and `HORIZON_PG_DATABASE` where they are not the defaults |
| `HORIZON_TEMPORAL_ADDRESS`, `HORIZON_TEMPORAL_NAMESPACE` | As the api's |
| `HORIZON_TEMPORAL_TLS_CERT`, `HORIZON_TEMPORAL_TLS_KEY` | On AWS (Temporal Cloud) |
| `HORIZON_KEY_SERVICE`, `HORIZON_GRANT_KEY` | As the api's; `HORIZON_KMS_REGION` where the pod's region is another |
| `HORIZON_OTLP_ENDPOINT` | The collector. Without it no alert of §5 can work |

**And only in its own:**

| Secret | Database role | Also |
|---|---|---|
| `horizon-worker` (the shared pod and `projection`) | `worker_rt` | The lake as the worker: `HORIZON_S3_BUCKET` and its endpoint and region; ClickHouse: `HORIZON_CH_URL`, `HORIZON_CH_KEY` |
| `horizon-worker-default` | `worker_rt` | Nothing |
| `horizon-worker-billing` | `worker_rt` | The lake and ClickHouse, as `horizon-worker` |
| `horizon-worker-audit` | `audit_rt` | The audit bucket, never the lake: `HORIZON_S3_BUCKET` and its endpoint and region |
| `horizon-worker-notifications` | `worker_rt` | `HORIZON_SMTP_HOST`, `_PORT`, `_FROM`, `_USER`, `_PASSWORD`, `_STARTTLS` or `_SSL`; `HORIZON_WEB_URL` |
| `horizon-worker-webhooks` | `worker_rt` | Nothing |
| `horizon-worker-identity` | `identity_rt` | `HORIZON_KEYCLOAK_MEMBERS_SECRET` ([how it is made](../../infra/keycloak/README.md)), `HORIZON_OIDC_ISSUER`, `HORIZON_WEB_URL`. To invite people of suppliers also `HORIZON_SUPPLIER_OIDC_ISSUER`, `HORIZON_KEYCLOAK_SUPPLIER_ACCOUNTS_SECRET` and `HORIZON_PORTAL_URL`; without them an invitation waits |

- **The store's identity.** On AWS no key: the pod's workload role, bound to its ServiceAccount (named as the Deployment), with the policies that Terraform outputs (`lake_policy_arns`, `audit_policy_arn`). On OCI, `HORIZON_S3_ACCESS_KEY` and `HORIZON_S3_SECRET_KEY`: the Customer Secret Key of the group that Terraform outputs (`lake_groups`, `audit_group`).
- **AWS keys.** The roles of the Deployments with ClickHouse (`horizon-worker`, `projection`, `billing`) go in `workers` of Terraform's `clickhouse_password_roles`. Each role goes in Terraform's `tenant_grant_verifiers` and `tenant_key_roles` (the audit worker's as `audit_worker`; in `workers`, the role of every other Deployment of §1, the shared pod's too), and gets the policy that `tenant_keys_policy_arns` outputs as `use`. `tenant_key_roles` also takes a `redrive` role, for the job that runs `admin projection-redrive`: it goes in `tenant_grant_issuers`, gets the policy `seal`, and trusts only that job's service account. Terraform cannot check that trust: a person does, before the first tenant is created. It does check that this is not the role of the job that creates tenants, nor the provisioner's. The first real re-drive then shows that the job works with `kms:Decrypt` refused. The workers' roles also use the keys through S3, for tenants' objects: that part comes with `lake_policy_arns`, not with `use`. Apply Terraform and give the operator job the new `tenant_key_policy` before the first tenant, then make the first check of [08 §6](../01-architecture/08-multi-tenancy-and-security.md#6-encryption-and-key-management). Name every role before the first tenant, since Terraform cannot tell if one is missing: a tenant's key keeps the policy it was made with ([08 §6](../01-architecture/08-multi-tenancy-and-security.md#6-encryption-and-key-management)).
- **Sandbox** needs a key service first ([#166](https://github.com/VoryxalSoftworks/project-horizon/issues/166)): without one no worker starts.
- `HORIZON_TENANT_KEY_PATTERN` is a name and comes from the values, as the size of the database pool does.
- **Database connections:** up to 5 for each replica of a worker of its own, 10 for `webhooks`, 15 for `projection`.

A worker that finds a credential that is not its own does not start, and its last log line names the variable. **One swap it cannot see:** the lake's bucket or key given to the audit worker, or the audit bucket's to another, since the variables have the same names. The store refuses what the other identity may not do, and the worker's activities fail (§5.3).

## 3. What each worker may connect to

The chart gives each worker of its own a NetworkPolicy: nothing connects to it, and it connects only to DNS and to what is listed here. The shared pod has none yet.

| Destination (`worker.network.destinations`) | Who | Port |
|---|---|---|
| `postgres`, `temporal`, `collector` | All | 5432, 7233, 4318 |
| `keyService`: the key service, and STS on AWS | All | 443 |
| `objectStore` | `billing`, `audit`, `projection` | 443 |
| `clickhouse` | `billing`, `projection` | 8443 |
| `mail` | `notifications` | 587 |
| `identityProvider` | `identity` | 443 |
| Any public IPv4 address | `webhooks` | 443 |

- **Before the first deploy, set the addresses** of `keyService`, `objectStore` and `identityProvider` in `infra/environments/<env>/worker.values.yaml`. They are not known until the environment is provisioned. Give single addresses, such as those of the VPC endpoints, and not the network's range: the Kubernetes API answers on port 443 there too. Set `port` where a service has another one.
- **An address that is missing is refused.** Without `keyService` no worker gets ready and the deploy rolls back. Without another, the worker's activities fail (§5.3).
- **Sandbox enforces no NetworkPolicy** ([hosting §8.2](../01-architecture/13-hosting-substrates-and-sandbox.md#82-network)). On AWS the network plugin does since the Terraform change of [#510](https://github.com/VoryxalSoftworks/project-horizon/issues/510), once a person applies it.

## 4. The order of a deploy

**Before the first deploy to an environment, and before a deploy that pins new weights**, a person publishes the weights of the pretrained forecasting models to its lake, with the operator's credentials. `<directory>` has a copy of the pinned version ([development workflow](../03-engineering/development-workflow.md) says how to get it); the command checks it.

```bash
uv run --project backend python -m horizon.entrypoints.admin publish-weights chronos_bolt_small --from <directory>
```

The compute worker fetches them when it starts, about 200 MB for each pod, and is ready only then. Without them it takes no work and the deploy rolls back. Its log says `not ready: a model's weights are not there`, with the command. While a deploy with a new pin waits like that, runs that start can fail with `run_inputs_changed`, since the old compute worker still takes them: so publish first. If they cannot be published yet, set `HORIZON_PRETRAINED_MODELS` to `false` in the Secret `horizon-worker`: runs then go without the model.

`_deploy.yml` does this on every deploy, to every environment:

1. **Stop** the audit and projection workers (`infra/scripts/stop-workers.sh stop`) and wait until their pods are gone. An old audit worker that seals after a migration can lock a wrong digest for years, and an old projection worker can write over a plan's locked cells.
2. **`helm upgrade`**: the migration Job, which first waits for ClickHouse (below), then every Deployment at the new version, those two with their replicas, which `--force-conflicts` (Helm 4) takes back from the stop.
3. **If the deploy fails or is cancelled**, `stop-workers.sh start` gives both back the replicas that they had, unless Helm already did.

Their work waits in Temporal meanwhile, usually 1 to 3 minutes: a planner's edit is applied once the deploy ends. The other workers of a queue of their own stop only while their own Deployment changes, and the shared pod is replaced gradually.

**The wait for ClickHouse.** An insert that a stopped projection worker had sent goes on without it, for up to 10 minutes. The migration Job (`clickhouse_migrate --wait-for-inserts`) takes the inserts into that worker's tables that run when it starts, on every replica, and waits until those have ended. Usually there is none. Inserts of the other workers, and later ones, are not waited for. It ends no query.

- It fails before any migration when an insert still runs after 4 minutes, and when ClickHouse or a replica does not answer. Its message says how many are left and for how long. Run the deploy again once they have ended; to see them, as the ClickHouse administrator: `SELECT query_id, user, elapsed FROM system.processes WHERE query_kind = 'Insert'`.
- Its ClickHouse administrator needs `SELECT` on `system.processes` and, on a cluster, `REMOTE`. Without one the wait fails; it never reads a part as nothing.
- A new ClickHouse table that this worker writes goes in `PROJECTION_TABLES` (`horizon.core.clickhouse_inserts`); a test names one that is missing.

**When something goes wrong:**

- **After a deploy that failed**, the version before runs again, also when the migrations were applied. Migrations keep the version before working (expand and contract). When a release says that its old worker must not run after its migration, stop that worker by hand until a deploy works.
- **A deploy that was killed** between the steps, such as one whose runner was lost, leaves both at 0. The next deploy starts them. To do it at once: `bash infra/scripts/stop-workers.sh start horizon horizon`.
- **To stop another worker by hand:** `kubectl -n horizon scale deployment horizon-worker-<name> --replicas=0`. The next deploy starts it again.
- **A release whose old worker of another queue must not run beside it** adds that worker to `workers` in the script, and says why there.

## 5. Alerts

The rules are in `infra/observability/alerts/workers.yaml`. The label `task_queue` says which worker; no metric names a tenant. The audit worker has [alerts of its own](audit-integrity.md#4-alerts) too.

### 5.1 WorkerQueueUnserved

SEV2. No process has polled the queue for 10 minutes. Its work waits in Temporal and ends at its own time limit, from 30 minutes on; the scheduler starts the daily work again the next day.

1. `kubectl -n horizon get deployment,pods -l app.kubernetes.io/component=worker`; for the shared pod, `-l app.kubernetes.io/name=horizon-worker`. A Deployment at 0 was left by a deploy that was killed: §4.
2. A pod that restarts: its last log line names the setting that is missing or refused (§2), Temporal or the grant key.
3. A pod that runs and is not ready: its log says why.
   - `not ready: the database does not answer`: check the password of its role and PostgreSQL.
   - `not ready: a model's weights are not there`: publish them (§4). It looks again every 30 seconds.
4. Every queue at once: Temporal, or the metrics don't arrive. Check the collector and `HORIZON_OTLP_ENDPOINT`.

### 5.2 WorkerQueueSlow

SEV3. Of the work that a worker took in the last 10 minutes, 1 in 20 had waited over 5 minutes, for 15 minutes.

1. At 01:15 UTC (audit) and 03:00 UTC (usage) every tenant falls due at once. If the wait shrinks by itself, nothing is wrong yet.
2. Otherwise add a replica (`worker.dedicated.<name>.replicaCount`, or `worker.replicaCount` for the shared pod) and check the database's connections (§2). On sandbox there is no room for one: find what is slow instead.

### 5.3 WorkerActivitiesFailing

SEV2. In 15 minutes at least 10 activities of the queue failed, and more than worked.

1. The worker's log has the error and the workflow. A dependency of that worker alone (§3) is the usual cause: the mail server, Keycloak, the object store, ClickHouse. A connection that times out may be an address missing in §3.
2. Fix the cause. Activities are tried again by themselves until their time limit.

A customer's endpoint that refuses a webhook is not a failed activity: `GET /v1/webhooks` and the delivery's log show it.
