# The scheduler

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-26 |
| **Related** | [ADR-0020](../02-adr/0020-scheduled-tenant-starts.md) · [Observability §3](../01-architecture/12-observability-and-reliability.md#3-alerting-principles) · [Incident response](incident-response.md) |

---

## 1. What it does

The scheduler (`python -m horizon.entrypoints.scheduler`, the Deployment `horizon-scheduler`) reads what is due from `core.due_work` every 30 seconds and starts it, tenant by tenant. Without it, no scheduled forecast run, retention, daily audit, usage count, mail or webhook starts. Runs that people start themselves go on.

Starting is not doing: each kind of work runs on a worker of its queue. The kinds:

| Kind (`core.due_work.kind`) | Queue |
|---|---|
| `forecast-run` | `horizon-forecast` |
| `projection-retention`, `run-retention`, `plan-retention`, `plan-freeze`, `plan-accuracy`, `supplier-copies` | `horizon-projection-load` |
| `outbox-dispatch`, `idempotency-purge`, `grant-runs-purge` | `horizon-default` |
| `daily-usage`, `monthly-invoice`, `clickhouse-users`, `support-keys` | `horizon-billing` |
| `daily-audit` | `horizon-audit` |
| `notification-mail` | `horizon-notifications` |
| `webhook-delivery` | `horizon-webhooks` |
| `members-sync` | `horizon-identity` |
| `scim-apply`, `supplier-access` | `horizon-identity` |
| `sample-load` | `horizon-ingest`, then `horizon-forecast` |
| `erased-records`, `sso-reminder`, `scim-key-reminder`, `support-access`, `sop-deadline`, `demand-review-deadline` | none: the scheduler does it itself |

The charts deploy a worker for each queue ([the workers](workers.md)). Work of a queue whose worker is down starts, waits and ends at its own time limit, and the scheduler counts it as started: `WorkerQueueUnserved` tells of it.

## 2. Before the first deploy to an environment

1. **The Secret `horizon-scheduler`**, in the environment's secret store, with its ExternalSecret. Without it the pods don't start and the deploy rolls back.

   | Variable | Value |
   |---|---|
   | `HORIZON_PG_HOST`, `HORIZON_PG_USER`, `HORIZON_PG_PASSWORD` | The `api_rt` role; also `HORIZON_PG_PORT` and `HORIZON_PG_DATABASE` where they are not the defaults |
   | `HORIZON_TEMPORAL_ADDRESS`, `HORIZON_TEMPORAL_NAMESPACE` | As the api's |
   | `HORIZON_TEMPORAL_TLS_CERT`, `HORIZON_TEMPORAL_TLS_KEY` | On AWS (Temporal Cloud) |
   | `HORIZON_KEY_SERVICE`, `HORIZON_GRANT_KEY` | As the api's; `HORIZON_KMS_REGION` where the pod's region is another |
   | `HORIZON_OTLP_ENDPOINT` | The collector. Without it no alert of §5 can work |

   Nothing else. It refuses to start with the api's other secrets (the lake, the cache, ClickHouse), and names them. `HORIZON_TENANT_KEY_PATTERN` and the caps `HORIZON_LIMITS_*` come from the api's values.
2. **On AWS**, the scheduler's pods use the api's workload role: it is the only one that issues grants (ADR-0020).
3. **On sandbox**, the key service comes first ([#166](https://github.com/VoryxalSoftworks/project-horizon/issues/166)): without one, neither the scheduler nor a worker starts.
4. **Database connections**: up to 17 for each replica (`HORIZON_PG_POOL_SIZE` and its overflow, and 2 for the records of started runs), on top of the api's.
5. **The alerts**: load `infra/observability/alerts/scheduler.yaml` into the environment's Prometheus.

## 3. Replicas, stopping and losing one

- Two replicas work at the same time on different rows. There is no leader, and one is enough to go on.
- **A normal stop** (a deploy, a drained node): the starts in progress finish, the other rows are given back, and the pod ends, usually in seconds. It has 120 seconds before it is killed.
- **A replica that dies**: the rows it had taken wait until their lease ends, 10 minutes at most, and then the other replica starts them. A start that is repeated has the same workflow id, and Temporal refuses the second one.
- **Pods not ready**: a pod is ready once it has reached Temporal, used the grant key and finished a tick on the database. It stays ready after that: the alerts tell of a later outage, not the pod's state. A pod that restarts misses a setting, Temporal or the grant key; one that runs and is not ready misses the database. Its log says which. The tenants' keys are first used by a start, so a wrong pattern shows in `SchedulerStartsFailing`.
- **A forecast run whose tenant has no free place** ([limits](../01-architecture/13-hosting-substrates-and-sandbox.md#53-workload-limits)) waits: its row is on hold (`held_until`) for 15 minutes at a time, and counts neither as late nor as stuck.
- **A slow Temporal or key service**: a tick begins starts for 2 minutes at most and gives the other rows back, so it ends, and reports its failures, within about 3.

## 4. Looking at what is due

As `api_rt`, or any role that reads `core.due_work`. It holds ids and times only:

```sql
SELECT kind, count(*) AS due, min(due_at) AS oldest,
       count(*) FILTER (WHERE attempts > 0) AS failing,
       count(*) FILTER (WHERE held_until > now()) AS on_hold
FROM core.due_work WHERE due_at <= now() GROUP BY kind ORDER BY oldest;
```

- `leased_until` in the future with `attempts` at 0: a replica has the row now. With `attempts` above 0: the start failed and is tried again then, after 10 minutes, 20, 40, and so on up to a day.
- `held_until` in the future: the tenant is not active ([offboarding](tenant-offboarding.md)). Its work waits, is looked at again every hour, and is neither late nor stuck.
- **Try a failing row now**, once its cause is fixed, instead of waiting for its next turn:

```sql
UPDATE core.due_work SET leased_until = NULL WHERE kind = '<kind>' AND attempts > 0;
```

Never change `due_at` or delete a row by hand: a forecast schedule only starts at its own due times.

## 5. Alerts

The rules are in `infra/observability/alerts/scheduler.yaml`. No metric names a tenant; the scheduler's log line `scheduled start failed` has the tenant, the kind and the error.

### 5.1 SchedulerLate

SEV2. The oldest row that could be started has waited more than 10 minutes, for 5 minutes. Rows on hold and rows waiting after a failure don't count.

1. Run the query of §4. Many kinds and a growing count: the replicas can't keep up, or their ticks are slow. Look at the time of the database's queries and of Temporal's starts, then add a replica (`scheduler.replicaCount`).
2. One kind only, with `attempts` at 0 and no lease: this version of the scheduler does not know the kind. It happens after a rollback; deploy the version that wrote it again.
3. Before a Monday morning, check the forecast runs first: a run that did not start can be started by hand in the app.

### 5.2 SchedulerStalled

SEV2. No replica has finished a tick for 10 minutes, or none ever did. No scheduled work starts.

1. `kubectl -n horizon get pods -l app.kubernetes.io/name=horizon-scheduler`. No pod, or one that restarts: its last log line names the setting that is missing or refused (§2).
2. Pods that run: the log line `scheduler tick failed` has the error, nearly always PostgreSQL. The api has the same problem then: follow that incident.
3. Pods that run and log nothing: delete one, and see whether the new one becomes ready.
4. Everything looks right: the metrics may not arrive. Check the collector and `HORIZON_OTLP_ENDPOINT`.

Nothing is lost meanwhile: due rows stay, and a schedule that missed several times starts once.

### 5.3 SchedulerStartsFailing

SEV2. In 15 minutes at least 10 starts failed, and more than worked.

1. The log line `scheduled start failed` has the error. Temporal unreachable or refusing the certificate, and the key service refusing the grant key, fail every kind.
2. Fix the cause. Rows are tried again by themselves; after a long outage, bring the rows that wait for hours forward with the update of §4.

### 5.4 SchedulerFailures

SEV3. Some starts have been failing for 15 minutes, and most work. Usually it is one tenant or one kind: find it in the log. `SchedulerWorkStuck` follows if it does not end.

### 5.5 SchedulerWorkStuck

SEV3. A row of the kind named has failed 3 times in a row or more, for 30 minutes. It is the only sign of a start that fails once a day by then.

1. Find the row: `SELECT * FROM core.due_work WHERE kind = '<kind>' AND attempts >= 3;`, and its error in the log.
2. Fix the cause, then try it now (§4). The alert ends when the start works.

Tenants that are not active don't count, but for the two kinds that go on while a tenant is closed: `daily-audit` and `erased-records`.
