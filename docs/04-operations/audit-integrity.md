# Audit integrity

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-26 |
| **Related** | [Security §10](../01-architecture/08-multi-tenancy-and-security.md#10-audit-log) · [Incident response](incident-response.md) |

---

## 1. What is checked

Each tenant's audit day is sealed into a digest, locked in the audit bucket. A check recomputes a period from `audit.events` and compares each day with its digest. A finding means the log, or the bucket, holds something it should not: treat it as a suspected tampering until shown otherwise.

```bash
python -m horizon.entrypoints.admin audit-seal --tenant <id> [--tenants-file F]
python -m horizon.entrypoints.admin audit-check --tenant <id> [--tenants-file F] --from 2026-12-01 [--to 2026-12-17]
```

Both run as the audit worker: the `audit_rt` database role and the audit bucket's identity. `audit-check` prints one line per finding, `<tenant> <day> <kind> [<event id>]`, and exits with 1 when it finds anything. A tenant that fails is named on stderr; the others still run.

The audit worker does both every day at 01:15 UTC for every enrolled tenant: it seals what is not sealed, then checks the last 35 days and the 7 that are about to lose their addresses, then clears the addresses and browsers of events older than 6 months ([data retention §6](data-retention.md#6-the-audit-log-and-usage-records)). Creating a tenant enrols it; `admin audit-enroll --tenant <id> [--tenants-file F]` enrols one made before. The commands above are for a missed day, or a longer period. Not deployed yet: the charts deploy the [scheduler](scheduler.md), and a deployed environment still needs a worker of the `horizon-audit` queue (`python -m horizon.entrypoints.worker --task-queue horizon-audit`) with the `audit_rt` role and the audit bucket's identity.

A tenant's first day is the earlier of its first event's day and its first digest's day.

**Months past their retention.** A month is dropped 5 years after it ended ([data retention §6](data-retention.md#6-the-audit-log-and-usage-records)). `audit-check` does not compare it, and says so on stderr: `<tenant> <month> not checked: dropped, more than 5 years old`. That is no finding. `not all checked: digests of it have expired` names a month over 6 years old that a hold kept without its digests: nothing can prove those days. A month dropped before its time, or events deleted from an old month that is still there, are `missing`.

## 2. Findings

| Kind | Meaning | First steps |
|---|---|---|
| `changed` | The event is in the log and in the digest, with another hash: a column was updated | Compare the row with backups of the day. Find who held `horizon_owner` or an administrator account then. |
| `cleared-early` | The address and the browser of the event are gone, and it is not 6 months old | Nothing in the product does that. As for `changed`; a backup of the last 35 days has what was removed. |
| `missing` | The digest has the event; the log does not: it was deleted | As above. Check whether a partition was dropped early: `audit.dropped_months` lists what the retention dropped, but whoever drops a partition can write there too. |
| `added` | The log has an event the digest does not: it was inserted into a sealed day | An event whose transaction committed more than an hour after its time lands here too: check its time against the seal's. Otherwise, as above. |
| `chain` | The digest does not follow the previous day's, does not match its own events, or the object is not a digest of that tenant and day | The digest object itself is wrong: check the bucket's access logs. `audit-seal` refuses to seal after such a day. |
| `no-digest` | A day that should be sealed has none | The seal did not run, or failed: run `audit-seal`, which seals, in order, every day after the newest digest. A late seal records the log as it is then: it cannot show a change made before it, so record the delay in the incident. A missing day *before* the newest digest cannot be sealed: only a removed digest leaves one, which is an incident (on OCI, possible only before the retention rule is locked). |
| `rewritten` | The digest's key was written again after the seal | The locked first version is the one compared. Find who wrote the second version with the audit worker's credentials, and rotate them. |

Every finding other than a `no-digest` fixed by a late seal is a security incident ([SEV1 or SEV2](incident-response.md#1-severity-levels)). Never alter `audit.events` to clear a finding: record the cause in the incident.

**The address of an event.** Six months after the event, an event without its address is as it should be, whoever removed it: a removal by hand has to be found before. The daily check looks at each event in the 7 days before. For an erased tenant nobody runs that check: use `audit-check` each month ([tenant offboarding §6](tenant-offboarding.md#6-certify)). A tenant on hold keeps its addresses, and the check cannot tell that one of them is gone against the hold.

**An event of a day sealed before API 0.24.0** that was already `changed` when the day was sealed again stays `changed` for good. So does one written after the migration and sealed by an old worker (§5).

**During an incident,** put the tenant on hold first ([data retention §2](data-retention.md#2-stop-it-for-a-tenant)): a finding does not stop the clearing.

## 3. What cannot be done

- A locked digest cannot be deleted, overwritten or have its retention shortened, by anyone, until it expires. That is the point: there is no procedure to "fix" a digest.
- A day is never sealed again. A digest written by mistake stays, and the incident explains it.

## 4. Alerts

The rules are in `infra/observability/alerts/audit.yaml`. Loading them into an environment's Prometheus is part of deploying its observability stack.

| Alert | Severity | Meaning | First steps |
|---|---|---|---|
| `AuditSealMissing` | SEV2 | One tenant has had no successful seal for 30 hours: a closed day has no digest | Find the tenant's `daily-audit` workflow in Temporal. `audit_seal_blocked` means its newest digest is not a digest: go to §2, `chain`. Otherwise fix the cause and run `audit-seal`. |
| `AuditCheckMissing` | SEV2 | One tenant's log has not been checked for 30 hours | As above, then run `audit-check` for the last 35 days. |
| `AuditAddressesLate` | SEV2 | One tenant's events may have kept addresses past their 6 months, for up to 3 days | Find the error of `audit.addresses.clear` in the tenant's `daily-audit` workflow. `audit addresses left for tomorrow` in the worker's log means that more than 1,000,000 were due: they go in the next days. |
| `AuditAddressesNeverCleared` | SEV2 | The tenant's log is sealed, and no clearing succeeded for a week, or ever | As above |
| `AuditRunsAbsent` | SEV2 | No tenant at all was sealed for 30 hours | Check that the audit worker runs, and the [scheduler's alerts](scheduler.md#5-alerts). |
| `AuditMismatch` | SEV1 | A daily check found something, of the `kind` named | The audit worker's log line `audit check found a mismatch` names the tenant, the day and the event. Go to §2. It fires again every day until the day leaves the 35 checked. |

## 5. Deploying API 0.24.0

An audit worker from before 0.24.0 must not seal a day after the migration `b5f1d2c7a983`: its digest would hold hashes of new addresses that can be guessed.

1. The deploy stops the audit worker before the migration ([workers §4](workers.md#4-the-order-of-a-deploy)). Run no `audit-seal` meanwhile.
2. It runs the migration, then starts the new audit worker.
3. Its first run seals every old day once more (`reseal.json`), before it seals a new one. Until then an old day has only its first digest. The first address is due 6 months after the first event, so there is time to repeat a run that failed.
4. Run `audit-seal` for each tenant whose erasure has begun: no daily run does it for them.

If an old worker did seal a day in between, the check names its new events as `changed` once the day was sealed again. Record it as an incident of the deploy.
