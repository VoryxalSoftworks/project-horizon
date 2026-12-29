# 12 · Observability & Reliability

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-29 |
| **Related** | [Infrastructure](11-infrastructure.md) · [Incident response](../04-operations/incident-response.md) |

---

## 1. Service level objectives

SLOs are measured monthly per cell. Error budgets drive release decisions: when a budget is exhausted, feature rollouts for that area pause until reliability work restores it.

| SLO | Indicator (SLI) | Target |
|---|---|---|
| **API availability** | Share of non-5xx responses for authenticated requests (excluding 429) | 99.9 % |
| **Grid read latency** | p95 of `grid:query` server time | < 300 ms |
| **Adjustment propagation** | p95 time from accepted to applied, scopes ≤ 50 k leaves | < 3 s |
| **Forecast run timeliness** | Share of scheduled runs finished before the tenant's "ready by" time (default Monday 08:00 local) | 99 % |
| **Ingestion freshness** | Share of scheduled syncs committed within 2 h of schedule (when the source is reachable) | 99 % |
| **Webhook delivery** | Share delivered within 5 min (endpoint healthy) | 99.5 % |
| **Copilot availability** | Share of conversations answered without system error | 99 % |

The weekly forecast run is a **business-critical batch**: Monday-morning demand reviews depend on it. It has its own on-call alert path and a fallback (§5).

## 2. Telemetry

```mermaid
flowchart LR
    APP["api / worker / copilot / Ray<br/>(OpenTelemetry SDK)"] --> COL["OTel Collector<br/>(DaemonSet + gateway)<br/>redaction, sampling"]
    BA["Bridge Agents<br/>(heartbeats, metrics)"] --> API2["api"] --> COL
    COL --> M["Metrics<br/>Prometheus / Mimir"]
    COL --> L["Logs<br/>Loki"]
    COL --> T["Traces<br/>Tempo"]
    M & L & T --> G["Grafana<br/>dashboards, alerts"]
    APP --> S["Sentry<br/>errors, releases"]
    G --> PD["On-call paging"]
```

- **OpenTelemetry** in every process: traces for requests and workflow activities (Temporal interceptors propagate context, so a forecast run is one trace tree across api → Temporal → Ray tasks), metrics (RED for services, USE for infrastructure, business metrics), structured JSON logs with `trace_id`, `tenant_id`, `user_id` (pseudonymous), `correlation_id`.
- **One OTLP contract everywhere**: a process exports traces, metrics and logs over OTLP/HTTP to `HORIZON_OTLP_ENDPOINT`, and every span inside a tenant context carries `tenant.id`. Deployed, the endpoint is the collector; locally it is the `lgtm` container of the local stack, which bundles a collector with Grafana, Loki, Tempo and Prometheus ([development workflow](../03-engineering/development-workflow.md#local-stack)).
- **Temporal workers**: starting a workflow puts the trace in its headers, so the request, the workflow and its activities are one trace. The SDK's own metrics (`temporal_*`: task slots, schedule-to-start latency, task failures, sticky cache size, labelled by `task_queue`, `namespace` and `instance`, the pod) leave every 60 s over the same OTLP endpoint. The SDK core exports them, so they carry `service_name=temporal-core-sdk`, not `horizon-worker`.
- **Redaction** in the process and the collector: an exported span names an error's type, never its message or stack trace (logs keep them); in the collector, known sensitive attributes dropped; no business values (quantities, prices, item descriptions) in logs or traces by policy, checked by a log-lint test.
- Grafana stack: hosted (Grafana Cloud) or self-hosted in-cluster. The choice is a cost and data-residency trade-off, recorded when Phase 0 starts. Logs containing tenant identifiers must stay in-region if self-hosted is chosen.
- **Business telemetry dashboards**: runs per day, series processed, run duration percentiles, DQ failure rates, adjustment volume, active users per tenant. Customer success uses the same signals for health scores.

## 3. Alerting principles

- Alert on **SLO burn rates** (multi-window, multi-burn-rate), not on raw CPU.
- Every alert has a **runbook link** and an owner. Alerts with no action are deleted.
- Outbox delivery (02 §5): `horizon.outbox.dispatch_lag` is the age of a tenant's oldest pending event when the scheduler looks. Alert when its p99 stays above 5 minutes for 15 minutes. The starter records it, so a stopped scheduler records nothing: the scheduler's own alerts (below) cover that. Alert on any increase of `horizon.outbox.events_parked`: an event whose consumers kept failing is waiting for a person, who fixes the cause and runs `admin outbox-redrive` (02 §5). Re-driven events keep their creation time, so the lag shows their real age, and its alert may fire, until they are delivered. `horizon.outbox.events_delivered` and `horizon.outbox.events_purged` count the rest. None carries a tenant.
- Notification mail (08 §9.1): `horizon.notifications.mail` counts the attempts by `outcome`, without a tenant. Alert when `server_down` grows for 15 minutes: the mail server is unreachable or refuses the sender, and mail older than two days is given up. `failed` deliveries keep their error's code in `notifications.deliveries`.
- Webhooks (08 §9.2): `horizon.webhooks.deliveries` counts the attempts by `outcome` (`delivered`, `deferred`, `failed`), without a tenant. Customers' servers fail on their own, so a single failure is not an alert. Alert when no attempt is `delivered` for 30 minutes while `deferred` grows: the worker's way out to the internet is probably closed. A tenant's own failures are in its delivery log.
- Scheduled starts ([ADR-0020](../02-adr/0020-scheduled-tenant-starts.md)), in `infra/observability/alerts/scheduler.yaml`. SEV2: `horizon.scheduler.lag`, the age of the oldest due start, stays above 10 minutes; `horizon.scheduler.last_tick` is more than 10 minutes old, or no replica reports it; or most starts fail (`horizon.scheduler.failures` against `horizon.scheduler.starts`). SEV3: failures grow for 15 minutes, or `horizon.scheduler.stuck` counts a row that failed 3 times in a row. A row that waits after a failure is stuck, not late, so one tenant's broken start never looks like a scheduler that stopped. Rows of a tenant that is not active are neither. No metric names a tenant. [Runbook](../04-operations/scheduler.md#5-alerts).
- Projection retention (02 §4.4): alert when a tenant's `projection-retention` workflow fails two weeks in a row; replaced runs then pile up in ClickHouse. A failed projection load already fails its run's workflow, and is re-driven with `admin projection-redrive`.
- Retention of runs and frozen plans (02 §4.4): alert when a tenant's `run-retention` or `plan-retention` workflow fails two weeks in a row; deleted runs may still have files. `forecast_run.expired` and `plan_version.expired` in the audit log carry `waiting`: above zero for many weeks, more falls due than the weekly cap lets go.
- Retention of the audit log and usage (08 §10, 02 §6): the daily audit and daily usage workflows do it last. A failure of it fails the workflow, after the seal, the check or the count was done. Nothing is due before 2032-01-01. The addresses of the audit log have their own alert, `AuditAddressesLate`: `horizon.audit.clear.last_success` is when a tenant last had none past its 6 months, or was on hold.
- Snapshot retention, demand and inventory (02 §2.4, §2.5): `horizon.ingestion.snapshots_removed` and `horizon.ingestion.files_removed` count what it removed, with no tenant. A warning `old snapshots were not retained` means one commit's retention failed; the next commit of the grain retries it. Any one of them is not worth an alert, but the same warning on most commits for a day is: check the worker's lake and database errors.
- Idempotency key purge (09 §3.4): each run records a span `idempotency.purge` with the keys removed, the batches and the seconds, and adds to the counter `horizon.idempotency.purged_keys`. Neither names the tenant. The scheduler's alerts cover a purge that does not start. A warning `idempotency purge stopped: a key stayed locked` now and then is expected; every day for the same deployment means a create holds its transaction open for more than 5 s.
- Grant record purge (08 §4.1): each run records a span `grant_runs.purge` with the records removed, the batches and the seconds, and adds to the counter `horizon.grants.purged_runs`. Neither names the tenant. The scheduler's alerts cover a purge that does not start.
- Audit integrity ([08 §10](08-multi-tenancy-and-security.md#10-audit-log)): the first rule file, `infra/observability/alerts/audit.yaml`, tested with `promtool`. `horizon.audit.seal.last_success` and `horizon.audit.check.last_success` are when each tenant's last daily seal and check finished; more than 30 hours ago alerts, and so does no seal at all. Any increase of `horizon.audit.check.findings` alerts as SEV1. The two gauges carry the tenant's id, unlike the other metrics here, so one tenant's missing seal is not hidden by the others. [Runbook](../04-operations/audit-integrity.md#4-alerts).
- Workers ([#510](https://github.com/VoryxalSoftworks/project-horizon/issues/510)): `infra/observability/alerts/workers.yaml` reads the Temporal SDK's metrics, by queue: no process polls it, its work waits over 5 minutes, or most of its activities fail. [Runbook](../04-operations/workers.md#5-alerts).
- The daily comparison of members ([08 §2](08-multi-tenancy-and-security.md#2-identity), [#511](https://github.com/VoryxalSoftworks/project-horizon/issues/511)): `infra/observability/alerts/members.yaml` reads `horizon.members_sync.last_success`, `.runs` by outcome and `.admins_lost`. SEV2: none for 30 hours, one refused because it would change too much, or a tenant without its last admin. SEV3: one that failed for the day. [Runbook](../04-operations/members-sync.md#4-alerts).
- The provisioner of tenants ([08 §4.5](08-multi-tenancy-and-security.md#45-creating-a-tenant-from-the-admin-console), [#589](https://github.com/VoryxalSoftworks/project-horizon/issues/589)): `infra/observability/alerts/provisioner.yaml`, loaded only where it is on. SEV3: `horizon.provisioner.last_tick` is more than 10 minutes old, or never was; `horizon.provisioner.lag`, the age of the oldest due request, stays above 10 minutes for 5; or `horizon.provisioner.waiting`, the age of the oldest open one, stays above 45 for 5. [Runbook](../04-operations/provisioner.md#6-alerts).
- Severity follows the [incident response](../04-operations/incident-response.md) levels: pages for SEV1 / SEV2 only; the rest go to a ticket queue.

## 4. Backups and disaster recovery

| Store | Mechanism | RPO | RTO |
|---|---|---|---|
| Aurora PostgreSQL | Continuous backup, PITR 35 days; daily snapshot copied to the DR region (encrypted) | ≤ 5 min (in region) / ≤ 24 h (cross-region) | ≤ 1 h (in region) / ≤ 8 h (region loss) |
| S3 lake | Versioning; cross-region replication of raw + curated + pinned outputs, deletions included | ≤ 15 min (replication) | ≤ 8 h (region loss) |
| ClickHouse | Daily backups to S3 (clickhouse-backup); can be **rebuilt** from lake + PostgreSQL | 24 h from backup; 0 by rebuild | ≤ 4 h from backup; ≤ 12 h full rebuild of a large cell |
| Redis | None (cache only) | — | Minutes (warm-up) |
| Temporal | Managed by Temporal Cloud | — | In-flight workflows re-driven from PostgreSQL state if the namespace is lost |
| Keycloak | Stored in Aurora | As Aurora | As Aurora |
| Secrets, KMS | Multi-region replica keys for DR region | — | — |

- **No copy of any store lives longer than 35 days**, in either region, and no lock keeps one longer: the certificate of a tenant's erasure gives that date ([ADR-0028](../02-adr/0028-erase-a-closed-tenant.md)). The lake has no Object Lock for the same reason; only the audit bucket has. After a restore, the erasures since the restored moment run again ([runbook](../04-operations/tenant-offboarding.md#8-after-a-restore-from-a-backup)).
- **Restore drills** quarterly: restore Aurora to a point in time in staging, rebuild ClickHouse from the lake for one large tenant, and record timings against the RTOs.
- A **full region-loss game day** yearly from Phase 2.

## 5. Resilience patterns

| Failure | Behaviour |
|---|---|
| Customer ERP unreachable | Sync retries with backoff; tenant alerted after 2 failures; forecast runs on the last committed snapshot and is labelled "data as of …" |
| Forecast run fails or is late | Temporal retries failed partitions; if the run still misses its "ready by" time, the plan version uses the **previous run rolled forward** (marked clearly) so the cycle is not blocked |
| Spot capacity unavailable | Karpenter falls back to on-demand for the ML pool, with a cost alert |
| ClickHouse replica down | Reads served by other replicas; writes continue (quorum of 2 of 3) |
| ClickHouse cluster unavailable | Grid becomes read-only from a degraded path (cached roll-ups); adjustments are accepted into PostgreSQL and applied when ClickHouse returns (the event log is the source of truth) |
| LLM provider outage | Copilot shows a degraded-mode notice; no other feature depends on the LLM |
| Temporal Cloud outage | New jobs queue in an outbox and start when the service returns; interactive small adjustments still work (inline path) |
| Bad deploy | Canary analysis rolls back automatically; feature flags as kill switches |

## 6. Capacity management

- Load tests (k6 for API / grid, Locust for mixed workloads, synthetic tenants of 20 k, 300 k and 2 M series) run before every release in staging and weekly on `main`. The **mixed-load benchmark** ([data platform §4.5](02-data-platform.md#45-workload-isolation)) is the reference test: grid latency is always measured while forecast loads, ingestion and exports run at the same time, never on an idle cluster.
- **Worker autoscaling** is driven by the p95 of `temporal_activity_schedule_to_start_latency` per task queue: add workers when it stays above **30 s for 5 minutes**. It measures what a tenant waits, whatever the queue's slot cap; slot use sits at 100 % on queues capped on purpose and says nothing about the backlog. The latency is only recorded when a task is picked up, so dashboards also watch for `temporal_worker_task_slots_available` at 0. The threshold is a starting value, to be tuned with the load tests.
- Capacity review monthly: ClickHouse disk / CPU, Aurora CPU / connections, Ray spot usage, Temporal actions.
- Per-tenant guardrails (concurrency, quotas) stop a single tenant from exhausting shared capacity ([security §9](08-multi-tenancy-and-security.md#9-usage-metering-and-limits)).
