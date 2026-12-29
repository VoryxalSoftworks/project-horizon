# Data retention

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-26 |
| **Related** | [Data platform §4.4 and §6](../01-architecture/02-data-platform.md#44-forecast-retention-per-run) · [Tenant offboarding](tenant-offboarding.md) |

---

Every Sunday, old forecast runs and old frozen plans of each enrolled tenant are deleted **for good**: from 04:30 UTC the plans, from 05:00 the runs. The rule, and what holds a run or a plan, is in [data platform §4.4](../01-architecture/02-data-platform.md#44-forecast-retention-per-run).

How long everything else is kept, and what deletes it, is in [data platform §6](../01-architecture/02-data-platform.md#6-data-lifecycle-and-retention). For the audit log and usage records, see [§6](#6-the-audit-log-and-usage-records) below.

## 1. Before a tenant is enrolled

New tenants are enrolled when they are created. For one made before:

1. Record its plan, and what its contract says about frozen plans if it says anything. Left out, `--frozen-plan-years` changes nothing; `plan` goes back to the plan's own period.

   ```bash
   python -m horizon.entrypoints.admin set-plan --tenant <id> --plan enterprise --frozen-plan-years 7
   ```

2. Look at what would go. It deletes nothing:

   ```bash
   python -m horizon.entrypoints.admin retention-preview --tenant <id>
   ```

   One line each: `run` or `plan`, its id, the day it ended or was frozen, and `due` or what holds it. `due_plans` is deleted too.

   | Held by | Meaning |
   |---|---|
   | `hold` | The tenant is on hold (§2) |
   | `published`, `plan`, `running_run` | The run is published, has a plan version, or is what a run being computed compares its models with |
   | `due_plans` | Every plan version on the run is itself `due`: the run is deleted the same night, after them |
   | `export` | An export of it has not expired |
   | `no_period` | No period is known for its frozen plans: record one |
   | `period_changed` | The plan or the period changed in the last 30 days |
   | `newer_draft` | A draft or a version in review was made from it |

3. Enrol it: `projection-retention-enroll --tenant <id>`.

## 2. Stop it for a tenant

For a lawsuit, or anything else that forbids deletion:

```bash
python -m horizon.entrypoints.admin retention-hold --tenant <id> --reference <request id>
python -m horizon.entrypoints.admin retention-hold --tenant <id> --release
```

The reference is the id of the request, never a person's name. A hold keeps the tenant's runs, frozen plans and usage records, and the addresses and browsers in its audit log. After the release, those older than 6 months go with the next daily audit. It also keeps **every month of the audit log, for every tenant**, because a month is one partition: release it as soon as it is not needed. It does not keep snapshots, uploads, exports or raw files from their own retention. It also refuses the [erasure](tenant-offboarding.md#5-erase) of a closed tenant, and stops one that is under way before its next piece: what is gone stays gone.

## 3. A plan or a period was recorded wrong

Correct it with `set-plan`. No frozen plan of the tenant is deleted for 30 days after any `set-plan`. To be sure, put the tenant on hold first. A hold or a `set-plan` waits for a pass that is running, and what that pass deleted is gone.

## 4. Something was deleted that should not have been

1. Put the tenant on hold.
2. `forecasting.expired_runs` and `planning.expired_plans` list what went and when, and the audit log has each pass (`forecast_run.expired`, `plan_version.expired`) with counts.
3. A run's files can be restored for 7 days, from the bucket's old versions. The rows in PostgreSQL come back only from a backup of the database, and those in ClickHouse are loaded again from the lake once both are back.

## 5. When a pass fails

Nothing has to be done by hand: the next pass goes on from the lists. If one fails two weeks in a row, read the workflow's error (`run-retention` or `plan-retention` on `horizon-projection-load`).

| Error | Meaning | Do |
|---|---|---|
| `the clocks of the caller and the database differ` | The worker's clock and the database's are more than a day apart. Nothing was deleted | Find out which one is wrong |
| `clickhouse` | ClickHouse did not answer or refused. The runs or plans are gone from PostgreSQL and still in the lists | Fix ClickHouse |

## 6. The audit log and usage records

Nobody has to enrol a tenant: the daily audit and the daily usage job do it, five years after a month ended. The first month, December 2026, is due on 2032-01-01.

- **Audit log.** One month a day at most, for all tenants at once. `audit.dropped_months` lists what went, and when. A dropped month comes back only from a backup of the database.
- **Addresses.** The IP address and the browser of an event go 6 months after it, tenant by tenant, with the daily audit (`audit.addresses.clear`). The rest of the event stays. The first ones, of December 2026, are due in June 2027. What was cleared comes back only from a backup, for 35 days.
- **Usage.** `usage.expired` in the tenant's audit log has how many days, warnings and invoices went. An invoice goes 5 years after the month it was due in.
- **During an incident** that concerns old events, put any one tenant on hold first (§2): it stops every drop.

**A hold that lasts.** Digests of the audit log are deleted 6 years after the seal, whatever is on hold, and one that was written again loses its locked first version after 5. Before a hold keeps a month of the log past its 5 years, turn off the lifecycle rule of the audit bucket (`digests` on AWS, `digests-delete` on OCI, in `audit.tf`), and turn it on again after the release. Without its digests a month cannot be checked: `audit-check` reports `no-digest`.

**Before December 2036**, a migration must add months to `audit.events`, while its last partition is still empty, and give them the vacuum settings of the others (`20261226_2000_audit_address_retention.py`). If it is forgotten, that partition collects every later event and is not dropped: data stays too long, and none is lost.

| What the drop answers (`audit.months.drop`, in the `daily-audit` workflow) | Meaning |
|---|---|
| `none` | Nothing is due |
| `dropped` | A month went |
| `held` | A tenant is on hold. `SELECT count(*) FROM audit.month_holds` says how many, and `tenant.retention_held` in each tenant's audit log which |
| `waiting` | A month already went today |
| `busy` | Another run was at it, or the log was in use for 2 seconds. The next run tries again |
