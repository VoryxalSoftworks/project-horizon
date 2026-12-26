# Data retention: forecast runs and frozen plans

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-26 |
| **Related** | [Data platform §4.4 and §6](../01-architecture/02-data-platform.md#44-forecast-retention-per-run) · [Tenant offboarding](tenant-offboarding.md) |

---

Every Sunday, old forecast runs and old frozen plans of each enrolled tenant are deleted **for good**: from 04:30 UTC the plans, from 05:00 the runs. The rule, and what holds a run or a plan, is in [data platform §4.4](../01-architecture/02-data-platform.md#44-forecast-retention-per-run).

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

The reference is the id of the request, never a person's name. A hold keeps the tenant's runs and frozen plans. It does not keep snapshots, uploads, exports or raw files, and a tenant that is erased is erased.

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
