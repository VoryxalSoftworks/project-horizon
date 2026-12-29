# Customer Onboarding

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-28 |
| **Related** | [Vision §7](../00-product/vision.md#7-success-metrics-for-the-company) · [Integrations](../01-architecture/03-integrations.md) |

**Goal:** first backtested forecast on the customer's data in **≤ 14 days**; first S&OP cycle in the product in **≤ 60 days**.

---

## 1. Timeline

Illustrative calendar: contract signed on 1 March.

```mermaid
gantt
    dateFormat  YYYY-MM-DD
    axisFormat  %d %b
    title Standard onboarding (contract signed on day 1)
    section Setup
    Kick-off, tenant, SSO            :a1, 2027-03-01, 2d
    Bridge Agent / connector install :a2, 2027-03-02, 4d
    section Data
    Extraction & mapping review      :b1, 2027-03-04, 4d
    DQ fixes, history validated      :b2, 2027-03-07, 4d
    section Forecast
    First run + baseline study       :c1, 2027-03-11, 4d
    section Process
    Hierarchies, roles, policies     :d1, 2027-03-15, 10d
    Planner training                 :d2, 2027-03-20, 10d
    First demand review (pilot)      :d3, 2027-03-30, 10d
    First full cycle in Horizon      :d4, 2027-04-14, 15d
```

## 2. Steps and exit checks

| Step | Owner | Exit check |
|---|---|---|
| Kick-off | CSM + customer S&OP lead | Goals, KPIs, scope (forecast level, buckets, horizon) agreed and recorded |
| Tenant & SSO | Customer IT + solutions engineer | Admins can log in through SSO; roles assigned |
| Connect data | Customer IT + solutions engineer | Agent heartbeat green or connector check passes; first raw batch received |
| Mapping & validation | Solutions engineer + customer analyst | Monthly totals match the customer's own reports within 1 %; DQ readiness score ≥ 80 |
| First forecast + **baseline study** | ML / solutions | Backtest report delivered: Horizon versus seasonal naive versus the customer's current method (if they have history of past forecasts) |
| Configure planning | Customer planning admin | Hierarchies, measures, S&OP template, inventory segments configured |
| Training | CSM | Planners complete 3 short sessions (grid & adjustments, accuracy & FVA, inventory) |
| First cycle | Customer S&OP lead | A plan version is published with snapshots frozen |

## 3. The baseline study

The baseline study is the most important sales and success artefact. It answers "how much better is this than what we do today?" with the customer's own data:

- Backtest windows on the last 12 months.
- Metrics at the customer's decision lag: WAPE, bias, by ABC class and by category.
- Comparison against seasonal naive and, when available, the customer's historical forecasts.
- An inventory view: the safety stock implied by the current policy versus Horizon's service-level-driven policy, and the investment difference at equal service.

## 4. Health after go-live

Customer success tracks per tenant: weekly active planners, cycles published on time, share of series touched, FVA trend, accuracy trend, DQ failures, open support tickets. A tenant with a declining health score triggers a CSM review.

## 5. Sample data for a trial

A prospect can see Horizon before sending any data. On an active tenant without data, the operator runs, with the API's database role:

```bash
python -m horizon.entrypoints.admin sample-load --tenant <id>
```

The scheduler then loads the sample and publishes a forecast. Watch the uploads and the forecast run in the web app.

- **Refused:** a tenant that has any upload or master data of its own, or is not active. Sample and real data never mix: a customer who signs gets a new tenant for their own data.
- **Run again:** safe at any time. It goes on where the load stopped, and changes nothing once a forecast is published.
- **A load that does not end:** `SchedulerWorkStuck` names the kind `sample-load` ([scheduler](scheduler.md)), and the scheduler's log says which step failed. The load goes on by itself once the cause is gone, except after a rejected file or a quarantined batch.

  | The log says | Do |
  |---|---|
  | The workflow `sample-files` did not write the files, or still has not | Read the log of the ingest worker. `HORIZON_SAMPLE_DATA_DIR` there means that it does not run the worker's image |
  | The workflow of a dataset keeps failing | Read the log of the ingest worker: the lake or the database refuses it |
  | A file was rejected, or a batch is `quarantined` or `failed` | The image's sample is wrong, which is a bug: report it. This tenant cannot be loaded again. Use a new one, after a release with the fix |
  | The forecast run did not end in a published forecast | Start a run in the web app. The load ends once any forecast is published |

There is no end date or limit on a trial yet ([#579](https://github.com/VoryxalSoftworks/project-horizon/issues/579)), and no public sign-up ([#580](https://github.com/VoryxalSoftworks/project-horizon/issues/580)).
