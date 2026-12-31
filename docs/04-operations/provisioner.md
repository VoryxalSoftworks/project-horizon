# The provisioner

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-30 |
| **Related** | [ADR-0031](../02-adr/0031-platform-admins-and-the-admin-console.md) · [Security §4](../01-architecture/08-multi-tenancy-and-security.md#4-tenant-isolation) · [The admin console's API](../01-architecture/09-api-design.md#the-internal-admin-console) |

---

## 1. What it does

A platform admin asks for a tenant in the admin console. The console only records the request, in `tenancy.tenant_requests`. The provisioner (`python -m horizon.entrypoints.provisioner`, with the api's image) looks there every 5 seconds and creates the tenant: its organization in Keycloak, its row and its key, and its scheduled work. It cannot reach ClickHouse, so it asks for the tenant's two users there: the [scheduler](scheduler.md) starts the work within 30 seconds, the [`billing` worker](workers.md) makes them, and the provisioner waits until they are there. Both have to run.

It opens no port and nothing can call it. It is one Deployment, `horizon-provisioner`, of the `horizon` release (`infra/helm/horizon/templates/provisioner.yaml`), off in every environment until somebody turns it on (§3). Where it is off, the command `admin create-tenant` takes the same steps, and a request made in the console waits, and says after 5 minutes that nothing works on it. Locally: `make provisioner`.

- **Nothing in the cluster connects to it, and it connects to four things** besides DNS: PostgreSQL, the identity provider, the key service and the collector (its NetworkPolicy). `sandbox` enforces no NetworkPolicy ([13 §8.2](../01-architecture/13-hosting-substrates-and-sandbox.md#82-network)).
- **One replica.** A deploy ends the old one before it starts the new one, and gives an attempt in progress the time to end: 180 seconds, and an attempt has 120.
- **It has an identity of its own,** the ServiceAccount `horizon-provisioner`, with no Kubernetes token. On AWS its workload role is bound to it.

## 2. What it holds

| Variable | Value |
|---|---|
| `HORIZON_PG_HOST`, `HORIZON_PG_USER`, `HORIZON_PG_PASSWORD` | The role `provision_rt`; also `HORIZON_PG_PORT` and `HORIZON_PG_DATABASE` where they are not the defaults |
| `HORIZON_OIDC_ISSUER`, `HORIZON_KEYCLOAK_PROVISIONER_SECRET` | The customers' realm and its client `horizon-provisioner` ([how the secret is made](../../infra/keycloak/README.md)) |
| `HORIZON_KEY_SERVICE`, `HORIZON_TENANT_KEY_PATTERN`, `HORIZON_TENANT_KEY_POLICY` | As the job of `create-tenant`; `HORIZON_KMS_REGION` where the pod's region is another |
| `HORIZON_OTLP_ENDPOINT` | The collector. Without it no alert of §6 can work |

- **Where each comes from.** The chart sets `HORIZON_PG_USER`, always `provision_rt`, and takes `HORIZON_TENANT_KEY_PATTERN` from the api's values. `HORIZON_OIDC_ISSUER` and `HORIZON_OTLP_ENDPOINT` are values (`provisioner.issuer`, `provisioner.telemetry.endpoint`). Every other one is a key of the Secret `horizon-provisioner`, which the chart names one by one: anything else put there never reaches the process.
- It refuses to start with anything else (anything of ClickHouse, the lake, the cache, Temporal, the grant key, another client's secret), and without one of its own. The last line it writes names the variable. Sandbox may lack the key service; no ClickHouse users are asked for then.
- **Nothing of ClickHouse is here** ([#608](https://github.com/VoryxalSoftworks/project-horizon/issues/608)). The worker makes the users as `<database>_tenant_users`, whose password is derived like tenants', so nobody stores it. The migration job makes that user, and the retention user, when there is none (`clickhouse_migrate --service-users`, which the chart adds where the provisioner is on).
- Only for that does the migration job make a MAC with `HORIZON_CH_KEY`, so its identity, the ServiceAccount `horizon-migrations`, needs the right to. Without it the job fails, and the deploy with it, before any pod changes.

## 3. Turn it on in an environment

It has nothing to do without [the admin console](admin-console.md#2-turn-it-on-in-an-environment). A person does each of these, in this order:

1. **The database role** `provision_rt` exists and can sign in ([08 §4.3](../01-architecture/08-multi-tenancy-and-security.md#43-database-roles-and-runtime-credentials)). The migrations give it its rights.
2. **On AWS, the rights.** Name the workload roles in Terraform's `clickhouse_password_roles`, the migration job's among them, and the provisioner's in `provisioner_role`, together with `tenant_key_roles`, and apply it. Terraform refuses either as a role that uses tenants' keys, and the provisioner's as one that makes ClickHouse passwords. An environment that named the provisioner's in `clickhouse_password_roles` moves it and applies again. Each role trusts its own ServiceAccount and no other, through the cluster's OIDC provider (IRSA): `horizon-provisioner` and `horizon-migrations`, in the namespace `horizon`. Terraform cannot see that trust, so a person checks it. The chart names each role on its account (step 5): one added by hand to `horizon-migrations` is gone at the next deploy, which makes that account again. Give the provisioner's the policy that `tenant_keys_policy_arns` outputs as `provision`, and the migration job's none.
3. **The Secret `horizon-provisioner`**, in the environment's secret store with its ExternalSecret, with the keys of §2. `HORIZON_TENANT_KEY_POLICY` is Terraform's output `tenant_key_policy`. Copy the policy again whenever Terraform changes it: each new tenant's key keeps the one it was made with.
4. **The Secret `horizon-migrations`** also has `HORIZON_CH_KEY` (Terraform's output `clickhouse_key`) and `HORIZON_KEY_SERVICE`. The scheduler and the `billing` worker run, with [their Secrets](workers.md#2-the-secret-of-each-worker).
5. **A pull request of its own** that changes `provisioner` in `infra/environments/<env>/horizon.values.yaml`: `enabled: true`, `issuer`, `telemetry.endpoint`, the single addresses of `identityProvider` and `keyService` (the key service's and, on AWS, the token service's), and on AWS `roleArn`. There it also sets `migrations.roleArn`. `ci` fails when one that is required is missing. In `sandbox` it also fails until the [capacity budget](../01-architecture/13-hosting-substrates-and-sandbox.md#51-capacity-budget) has room. The next deploy starts it, and `smoke.sh` checks it.
6. **The alerts,** once it is ready: load `infra/observability/alerts/provisioner.yaml` into the environment's Prometheus. Not before, and in no other environment: `ProvisionerStalled` also fires where the process never ran.

Then make the first check, before a customer's tenant: ask for a synthetic tenant in the console, and see it become active. On AWS, also see that the provisioner's role is refused a data key: `aws kms generate-data-key --key-spec AES_256 --key-id alias/horizon-<env>-tenant-<id> --encryption-context horizon:key_ref=alias/horizon-<env>-tenant-<id>`, run as that role, answers `AccessDeniedException`.

**A provisioner that does not get ready rolls the whole deploy back,** the customers' roles included, since they are one release. The version before goes on running.

| It stops a deploy | It does not |
|---|---|
| A key of its Secret that is missing, or a setting that it refuses | A wrong secret of its Keycloak client |
| A database address, role or password that is wrong | A key service that does not answer, or a scheduler or `billing` worker that does not run |

What is on the right shows in the first request, as its reason (§5).

To turn it off, set `enabled: false` and take its alerts out of Prometheus. Requests that wait stay, and go on when it is on again.

## 4. How a request goes

| State | What it means |
|---|---|
| `waiting` | Nobody took it yet, or an attempt met an outage and the next one is at `next_attempt_at` |
| `creating` | An attempt is under way: 2 minutes at most |
| `done` | The tenant is complete |
| `failed` | It will not be tried again. Ask for the same slug and name again in the console: what is there is found, and there is never a second tenant |

An outage is tried again after 30 seconds, 1, 2, 5 and 10 minutes, then the request fails. A process that stops in the middle leaves the request `creating`; it is taken again 5 minutes after it was taken. At most 20 requests wait, and at most 50 are begun in 24 hours, without those that ended before anything was made. Ended requests are deleted after 90 days.

## 5. When it does not work

| What the console says (`reason`) | What to do |
|---|---|
| It has not moved for more than 5 minutes | The provisioner is not running, or does not reach the database. Read its log: a wrong setting stops it at the start |
| `identity_provider_refused` | The client's secret or its roles are wrong: [the realm's README](../../infra/keycloak/README.md). Correct it, then ask again |
| `identity_provider_unavailable` | It is down, or the network policy does not let the provisioner reach it. Ask again once it is solved |
| `clickhouse_unavailable` | The tenant's ClickHouse users were not made within 75 seconds. Look at the scheduler, then at the `billing` worker, whose workflow `clickhouse-users` of the tenant says in Temporal what failed: ClickHouse, the key service, or a missing `<database>_tenant_users`, which the migration job makes (§2). Ask again once it is solved |
| `key_service_unavailable` | The key service did not answer, or refused: `error`, in the log line of the attempt, says which |
| `clickhouse_refused` | Only on requests that ended before 2026-12-30: ask again |
| `organization_conflict` | Keycloak has an organization with this slug that names no tenant, names another one, or is disabled. Find out whose it is before changing it |
| `slug_taken` | Another tenant has the slug, or had it: an erased tenant keeps it for 5 years. Use another. Also when the command `create-tenant` made the tenant meanwhile: it is there, and the request leaves it as it is |
| `daily_limit` | 50 requests were begun in the last 24 hours. The others go on by themselves. If the team did not ask for them, treat it as an [incident](incident-response.md): somebody has a platform admin's session or the console |
| `unexpected` | The log has the error, with the request's id |

**Requests that nobody should carry out** (the console, or a platform admin's session, was in other hands). Stop the provisioner first: `kubectl -n horizon scale deployment horizon-provisioner --replicas=0`. A deploy starts it again. No role of the product can end them, so the database's administrator does, for the ids that were looked at:

```sql
UPDATE tenancy.tenant_requests
SET state = 'failed', reason = 'invalid_request', leased_until = NULL, ended_at = now()
WHERE ended_at IS NULL AND id IN ('<id>', '<id>');
```

Then start it again, with `--replicas=1`. Tenants that were made already are closed as any other ([offboarding](tenant-offboarding.md)); `tenant.created` in their log names who asked.

A request that nobody asks for again can leave an organization in Keycloak without a tenant. It has no member and opens nothing; the next request for that slug uses it.

## 6. Alerts

The rules are in `infra/observability/alerts/provisioner.yaml`. Both are SEV3: no customer waits for the provisioner, and `admin create-tenant` does the same work. They read three metrics, refreshed after each look and each attempt, none of which names a tenant: `horizon.provisioner.last_tick`, when a look last worked; `horizon.provisioner.lag`, the seconds since the oldest due request fell due; and `horizon.provisioner.waiting`, the seconds since the oldest request that has not ended was asked for. `horizon.provisioner.requests` counts the attempts by the state they led to. A request that failed has no alert: who asked sees it, and what to do.

### 6.1 ProvisionerStalled

No look for requests, and no attempt, has worked for 10 minutes, or none ever did.

1. `kubectl -n horizon get pods -l app.kubernetes.io/name=horizon-provisioner`. No pod: it was turned off, and its alerts were left, or somebody scaled it to 0 (§5). One that restarts: its last log line names the setting that is missing or refused (§2). One that does not start: `describe` names the key that its Secret lacks.
2. A pod that runs: the log line `the look for requests failed` has the error, nearly always PostgreSQL. The api has the same problem then: follow that incident.
3. A pod that runs and logs nothing: delete it, and see whether the new one becomes ready.
4. Everything looks right: the metrics may not arrive. Check the collector and `HORIZON_OTLP_ENDPOINT`.

Nothing is lost meanwhile: requests wait. For one that cannot, end it first as at the end of §5, then use `admin create-tenant`.

### 6.2 ProvisionerRequestsLate

For 5 minutes, a request that is due has waited more than 10 minutes for its turn, or one has not ended more than 45 minutes after it was asked for. Alone, a request that meets an outage fails before that: six attempts and the waits between them take 30.5 minutes at most. Several at once can fire it, since one is carried out at a time.

1. Open the requests in the console. **`daily_limit`:** 50 were begun in 24 hours. If the team did not ask for them, it is an [incident](incident-response.md): stop the provisioner, and see §5.
2. **Several requests and slow attempts:** one is carried out at a time. The log lines `a request for a tenant did not work` say which store is slow or down.
3. **One request that stays `waiting` with nothing before it:** look at `ProvisionerStalled`, and at the database's locks.
