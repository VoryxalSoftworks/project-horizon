# 02 · Data Platform

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-27 |
| **Related** | [ADR-0004](../02-adr/0004-postgresql-system-of-record.md) · [ADR-0005](../02-adr/0005-clickhouse-and-parquet-lake.md) · [Integrations](03-integrations.md) |

---

## 1. Overview

```mermaid
flowchart LR
    SRC["Sources<br/>Bridge Agent · connectors ·<br/>file upload · API"] --> RAW
    subgraph Lake["S3 lake (source of truth for facts)"]
        RAW["raw/<br/>as received, immutable"]
        CUR["curated/<br/>canonical, validated,<br/>snapshotted"]
        FEAT["features/<br/>ML-ready panels"]
        OUT["outputs/<br/>forecast runs, backtests,<br/>model artifacts"]
    end
    RAW -->|"conform + validate"| CUR
    CUR -->|"feature build"| FEAT
    FEAT -->|"train / forecast (Ray)"| OUT
    CUR -->|"load"| CHF[("ClickHouse<br/>facts")]
    OUT -->|"load"| CHO[("ClickHouse<br/>forecasts")]
    PG[("PostgreSQL<br/>adjustments, metadata")] -->|"propagate"| CHP[("ClickHouse<br/>plan cells")]
```

Three layers, each with one job:

| Layer | Technology | Job | Rebuildable from |
|---|---|---|---|
| **Lake** | S3 + Parquet (Zstd), Polars / DuckDB / PyArrow to read and write | Durable, immutable, cheap storage of every fact and ML output; the input to ML | — (source of truth) |
| **System of record for state** | Aurora PostgreSQL 16 | Metadata, configs, master data, adjustment log, workflow state | — (source of truth) |
| **Serving** | ClickHouse | Fast aggregation for the grid, dashboards, copilot queries, accuracy reports | Lake + PostgreSQL |

## 2. Ingestion pipeline

Every ingestion, whatever its source, is a **batch** handled by the `IngestBatchWorkflow`:

```mermaid
stateDiagram-v2
    [*] --> Received: file / agent push / connector pull
    Received --> Staged: write raw/ (immutable)
    Staged --> Conformed: map to canonical schema
    Conformed --> Validated: data quality rules
    Validated --> Quarantined: blocking errors
    Validated --> Committed: pass or warnings only
    Quarantined --> Conformed: user fixes mapping / re-uploads
    Committed --> Loaded: curated snapshot + ClickHouse load
    Loaded --> [*]
```

1. **Receive.** The payload lands in `raw/` with a `batch_id`, source, entity type, checksum and row count. Raw objects are protected with S3 Object Lock (governance mode, 90 days), so even an operator mistake cannot delete them.
2. **Conform.** A per-connector mapping (declarative YAML, versioned) maps source columns to the canonical model, converts units and normalises codes. Mappings are tenant-editable in the UI with a live preview.
3. **Validate.** Data quality rules run in-process with PyArrow compute, on the batch's table in `raw/` (§2.2). Results are stored as a **DQ report** in PostgreSQL and shown to the user.
4. **Commit.** Valid rows are merged into the curated table, producing a new **data snapshot** (`snapshot_id`). Facts use window replace (§2.1): the batch committed last wins. Master data keeps its history (SCD2, `valid_from`). Demand history (§2.4), inventory, items, locations, customers, channels and item-locations are built (§2.5); hierarchies follow.
5. **Load.** The changed partitions are loaded into ClickHouse.

### 2.1 Load modes

| Mode | When | Behaviour |
|---|---|---|
| `full` | Initial load, master data | Replace the entity for the tenant; records missing from the batch are marked inactive |
| `incremental` | Daily / weekly facts | Upsert by business key over a declared date window; the window is fully replaced, so late corrections and deletions in the ERP are captured |
| `append` | Event-like data (POS) | Insert only |

The **window replace** strategy (for example "re-send the last 8 weeks every day") is the default for ERP facts. ERPs often change past invoices (returns, cancellations), and change-data-capture from on-premise ERPs is unreliable.

### 2.2 Data quality rules

| Rule | Severity | Example |
|---|---|---|
| Schema / type conformance | Blocking | Quantity is not numeric |
| Declared grain | Blocking | A weekly file has a date that is not a Monday, or a row without its location |
| Referential integrity | Warning or blocking (configurable per tenant) | Sales row references an unknown item |
| Duplicate business keys, or rows at the grain | Blocking | Same item, location and week twice |
| Volume anomaly | Warning | Row count of the batch is 60 % below the trailing median |
| Distribution shift | Warning | Total quantity of the week is outside 5 σ of the trailing 12 weeks |
| Freshness | Warning → alert | No new demand data for 2 cycles |
| Negative quantities | Info (treated as returns) | Credit notes |
| Future-dated history | Blocking | Invoice dated next month |
| Gaps in a series | Warning | No row for 3 weeks between two weeks with sales |

A batch with a blocking finding ends `quarantined`; otherwise it ends `validated`, with its warnings in the report. The verdict and the report are stored in one transaction, so no batch has one without the other. Findings carry the rule, a count and row numbers, never a value.

For demand history the report also counts the periods of each series, between its first and last row ([domain model §4.1](01-domain-model.md#41-grain-and-observation-states)):

| Count | Meaning |
|---|---|
| `observed` | Recorded periods, recorded zeros included |
| `zeros` | The part of `observed` recorded as zero |
| `censored` | Periods limited by a stockout |
| `missing` | Periods with no row, or marked missing. Never read as zero |
| `longest_gap` | The most consecutive missing periods |

- `observed + censored + missing` equals the periods of the series.
- The totals cover every series. At most 50,000 series are listed, the most missing first.
- Each listed series carries its codes (item, location, …), so the tenant knows where to look. Only that tenant can read them, and no log has them.
- While the grain is broken the counts are left out: they would mislead.

#### Rules that compare with what the tenant has

**Referential integrity** (`unknown_code`, one finding per key column) is checked on demand history, inventory and item-locations. A code is known when a master data load put it there, active or not; a placeholder is not. A key whose master data is empty is not checked: there is nothing to compare with. It is a warning until a tenant admin makes it blocking (`PUT /v1/dq-settings`), and the choice applies to batches checked from then on. It applies to a first batch too. When it is a warning as the batch commits, the commit adds a placeholder to master data for each unknown code of the grain's keys (of an item-location, its item and its location), in the same transaction: an entity marked `placeholder`, named by its code, with neutral required values (unit `UN`, an active item, a `virtual` location), and a history row. Until a master data load of the code replaces its values and clears the mark, it is still reported as unknown and it does not count as an item with master data in the readiness score; a full load that leaves it out makes it inactive, like any code. A hierarchy may place a placeholder, as it may any entity. The codes are looked up before the commit takes any lock, and the commit takes the catalog lock of a dataset only when it has codes to add. A blocking setting makes none ([#246](https://github.com/VoryxalSoftworks/project-horizon/issues/246)).

The other three compare a batch with the **committed** batches of the same dataset and grain. They are always warnings, and a first batch raises none. They are skipped while the grain is broken.

| Rule | Finding | When |
|---|---|---|
| Volume anomaly | `volume_anomaly` | The batch has less than 40 % of the median row count of the last 8 committed batches |
| Distribution shift | `distribution_shift` | The total of a period (`quantity`, or `on_hand` for inventory) is more than 5 σ from the mean of the 12 buckets before it, at least 4 of which have data. With σ = 0, any difference counts |
| Freshness | `stale_data` | The newest period, committed or in the batch, is 2 or more buckets before the bucket of the day of ingestion. `count` is that distance |

- A *bucket* is the grain's day, week or month.
- Each checked batch leaves a small **profile** (rows, first and last period, total per period) in `ingestion.dq_batch_profiles`. The comparisons read profiles, never earlier files. Of those they read the totals only of batches with periods in the 12 buckets that newer batches did not replace, so sending the whole history every day costs one profile, not all of them. Totals follow the window replace of §2.4: a batch takes the place of every earlier period between its first and its last.
- Inventory gets all three comparisons, on `on_hand`. Items, locations, customers and channels have no period, so only `volume_anomaly` applies to them. Hierarchy batches are not committed ([#242](https://github.com/VoryxalSoftworks/project-horizon/issues/242)), so nothing is compared with them.
- Two batches checked at the same time do not see each other.
- Daily increments after a large initial load raise `volume_anomaly` until the median follows.
- A tenant that stops sending files raises nothing: the alert for that needs a scheduler and follows later.

The **data readiness score** (§2.6) is per tenant. Onboarding uses it ([customer onboarding](../04-operations/customer-onboarding.md)).

### 2.3 File upload

A file upload (CSV, XLSX or Parquet, the format of Bridge Agents) is the first source that runs this pipeline. The code is in `horizon.modules.ingestion`.

1. **URL.** The API records an upload and returns a pre-signed PUT URL for `uploads/{upload_id}/source.<ext>`. The URL is good for 15 minutes and for one exact size, content type and tag. It is also write-once (`If-None-Match: *`). The tenant sends the file straight to the lake, so the bytes never pass through the API.
2. **Inspect.** A workflow on the `horizon-ingest` task queue checks the file:
   - the real size against the declared size;
   - the type from the file's own bytes, not its name;
   - the header row, or the columns of a Parquet file.

   It records the file's SHA-256 and the header. If a check fails, it rejects the upload with a reason code. While the URL still works, a file that hasn't arrived yet is waited for. Once the URL has expired, the upload is rejected as not received.
3. **Map.** A tenant's column mapping is saved per dataset and *header signature*, the set of the file's column names. The next file with the same columns reuses it. A mapping says, for each canonical column, which source column or constant it comes from. It also says how the file writes dates and decimals, because Brazilian exports use `dd/mm/yyyy` and `1.234,56`. For demand history and inventory it declares the grain: the key columns and the period (day, week or month) of one row.
4. **Stage.** A second workflow reads the file, which must still match its SHA-256. It never evaluates XLSX formulas. It conforms the file to the dataset's contract and writes it to `raw/{dataset}/ingest_date=…/batch={batch_id}/`.
   - The batch keeps the mapping it used and links to the original file. The file is never rewritten, and it follows the `uploads` retention (§6).
   - An upload has at most one batch, so starting ingestion again changes nothing.
   - Asking again for another dataset or mapping is refused.
   - If any value doesn't fit, or the file has no data rows, the batch fails with counts and row numbers per column, never the values. The tenant then uploads a corrected file.
5. **Validate.** The same workflow runs the rules of §2.2 on the staged table and stores the report. The batch becomes `validated` or `quarantined`. To correct a quarantined batch, the tenant uploads the file again, with a corrected file or mapping.

6. **Commit.** A validated batch ends `committed`: demand history and inventory in a new snapshot (§2.4, §2.5), items, locations, customers, channels, item-locations and hierarchies in the catalog (§2.5). A hierarchy file holds one of levels, nodes or leaves, and the three load together: a hierarchy batch waits, `validated`, until each of the three has one.
7. **Profile.** After a demand history commit, the workflow reads the new snapshot for the readiness score (§2.6). If this fails the batch stays `committed`, and the next snapshot is profiled again.
8. **Load.** Last, the new demand snapshot's month files are loaded into ClickHouse (§4), so that its rows can be browsed without a forecast run. If this fails the batch stays `committed`, and the files are loaded with the next snapshot that lists them, or before a forecast run on this one is published. The step is skipped when the ingest worker has no ClickHouse settings, so give both the ingest and the projection workers the same ones. Inventory is not loaded.

One ingest worker handles at most 4 files at once, and each takes up to about 1 GB of memory. A CSV, an XLSX or a master data file, of at most 2,000,000 rows, is held whole while it is staged, checked or committed. A larger Parquet extract never is (below). More files wait in Temporal, so give the pod memory for 4, temporary disk (about 4 GB for a file of 150 million rows, 12 GB for the largest accepted one), and add pods for more load.

**Parquet files** ([#317](https://github.com/VoryxalSoftworks/project-horizon/issues/317)) come mostly from Bridge Agents. A file of 500 MB can hold 150 million rows, and says itself how large its pages are, so it is neither trusted nor held:

- **A process of its own** reads it (`parquet_process`), with 1 GiB of memory (on Linux), 10 minutes, no credentials and one file to read. A file that breaks a limit or crashes the library ends that process, and only its own upload fails.
- **Rows are read 65,536 at a time**, whatever the row groups, and only the columns that the mapping names.
- **Rows.** A fact extract has no fixed limit: it may have one row per byte of its file (real ones take 3 to 5 bytes a row), or 2,000,000 if that is more. A master data file has at most 2,000,000 rows, since the catalog loads it in one transaction.
- **Types.** Dates, numbers and whole-number codes are read as their types, never through text. A timestamp is a date only at midnight, on the calendar of its own zone. A decimal becomes the nearest double. Text columns follow the mapping's options, as in a CSV. A value that does not fit fails the batch, with its row number, and is never rounded or cut.
- **Refused files** get a reason code: `encrypted`, `unsupported_columns` (nested, or more than 2,000), `limits_exceeded`, `too_many_rows`, `invalid_header` or `unreadable`.

**Large batches.** A fact batch above 2,000,000 rows is checked and committed in pieces, on temporary disk, with the same report and rows as a whole one:

- The check spreads the rows by a hash of the grain's keys, about 500,000 in each piece, so that all rows of a series are together. A piece above 4,000,000 rows has series with far more rows than periods: the batch is quarantined with `series_too_long`.
- The commit sorts the rows into pieces of about 1,000,000, by month and series, and writes each month's files as it goes.
- What a killed worker leaves on the temporary disk is removed by the next activity after its container restarts, or after an hour.
- Measured with 20 million rows on a busy development PC: 13 s to stage, 54 s to check and 43 s to commit, with at most 860 MB in the worker and 440 MB of temporary disk.

A workflow that runs out of retries, for example because the store or the database is down for several minutes, leaves its upload waiting or its batch `staging`, `staged` or `validated`. Asking again (`complete_upload`, or `start_ingestion` with the same dataset and mapping) resumes it: when the attempt's workflow ended without completing, the API takes the next attempt with a compare-and-set on the row's `run_attempt` and starts it under its own workflow id (`<upload_id>.r<n>`, with its own grant). Of concurrent requests only one takes it, and the others start the same id, which runs once. A resumed stage workflow starts from the batch's state, so a validated batch goes on to its commit. A workflow that failed, timed out or was terminated counts as ended; one that completed does not, so a validated hierarchy batch waiting for the others is not resumed: the last of the three is, and its commit loads all three. An attempt that keeps failing is started at most 100 times. A finished upload or batch is never resumed.

The API serves this flow at `/v1/uploads` and `/v1/batches` ([API design §4](09-api-design.md#4-bulk-data-endpoints)). Run the ingest worker locally with `python -m horizon.entrypoints.worker --task-queue horizon-ingest`.

**Sample data** ([#49](https://github.com/VoryxalSoftworks/project-horizon/issues/49)). A trial tenant starts with synthetic data: 500 series and three years of weeks, up to the week before the worker's image was built. The code is in `horizon.modules.trials`. The operator asks for it ([customer onboarding §5](../04-operations/customer-onboarding.md#5-sample-data-for-a-trial)), and the scheduler takes one step at a time (`sample-load`):

1. A workflow on `horizon-ingest` writes the nine files, which only the worker's image has, to `uploads/{upload_id}/`. No pre-signed URL is made.
2. The scheduler records the nine uploads, in one transaction. From here they go through steps 2 to 8 above, like any other: master data first, then hierarchies, then demand and inventory.
3. It starts a forecast run with the web app's default settings, and ends once a run is published.

Every id comes from the tenant's, so a repeated or interrupted load makes nothing twice. A tenant with uploads or master data of its own is refused, and the load stops if the tenant uploads a file.

### 2.4 Demand snapshots

A **demand snapshot** is one version of a tenant's demand history at one grain. It is never modified, so a forecast run that keeps its id reads the same rows later.

- **Content.** A snapshot records its grain, version, the batch that made it (and so that batch's DQ report), the source batches, its row count and how many earlier rows it replaced.
- **Window replace.** A batch replaces every earlier row of its grain between its first and its last period. Rows outside that window stay. A series with rows in the window before, and none in the new batch, has none there afterwards: send complete periods, not only the changed rows.
- **Declared window** ([#507](https://github.com/VoryxalSoftworks/project-horizon/issues/507)). The window of a file is its first and last row. A Bridge Agent's batch of a source mapping says which periods it read, and all of them are replaced, so a period that lost all its rows in the source is emptied, also at the edge. A row outside it quarantines the batch (`outside_window`). A batch with no row at all fails (`empty`) and changes nothing: a lost right or a broken view in the source looks the same, and must not erase history.
- **One line per grain.** Versions count up within a tenant and grain. A weekly file never replaces rows of a daily history.
- **Order.** When two files cover the same periods, the one committed last wins, which may not be the one uploaded last. To correct a period, send the correction after the first file is `committed`.
- **Automatic.** A validated batch is committed by its workflow. Warnings do not stop it; a quarantined batch makes no snapshot.
- **Files.** Each file holds rows of one calendar month. A new snapshot lists the files of the months it did not touch and writes only the others, so the cost follows the batch, not the history. A month of up to 1 million rows is kept as one file. In a larger month the batch adds its own files, and only the earlier files that its window cuts in two are read and rewritten, one at a time: a tenant that sends a day at a time never rewrites the month.
- **Integrity.** The list of files, with the row count and SHA-256 of each, is in PostgreSQL (`ingestion.demand_snapshots`, `ingestion.demand_snapshot_files`). A reader refuses a file that does not match. The runtime roles may insert and read these rows, never update or delete them.
- **Concurrency.** Snapshots of a grain are added one at a time, under a lock held only for the transaction that records them, never while files are written. A batch whose months did not change meanwhile keeps the files it wrote; otherwise it merges again, so no rows are lost. Files that no snapshot lists, left by such an attempt, are never read.

**Retention** (§6; `horizon.modules.ingestion.application.retention`). After a batch commits a demand snapshot, its workflow applies the retention to that tenant and grain:

- **Versions.** The newest 26 versions stay, and so does every version that a forecast run references. Older ones go, at most 50 per commit, so a backlog clears over the next commits. `forecasting.runs` has a foreign key to its snapshot, so a run registered while its snapshot is being removed makes one of the two fail, and a retry keeps the snapshot.
- **Who removes them.** The rule is the database function `ingestion.remove_demand_snapshots`, which only `worker_rt` may execute. The runtime roles still cannot update or delete snapshot rows, so a worker can apply this rule and nothing else. The function refuses to keep fewer than 26 versions. It refuses to run without a bound tenant, names that tenant in every statement, and refuses to run if its owner could bypass RLS. It takes the grain's lock itself, the one a commit takes.
- **Audit.** Each removal is a `demand_snapshot.removed` audit event, with the version and the number of its files to delete.
- **Files.** A removed version's files are deleted once no remaining snapshot lists them, so a file that a newer version shares stays. On the versioned bucket a delete leaves a delete marker, and the earlier version stays for 7 days (§6).
- **Orphan files.** Once a day per tenant, the worker sweeps `curated/demand_history/` and `curated/inventory_snapshot/`, whichever dataset the commit was of. It deletes the files that no snapshot lists, under the prefixes of attempts that are not snapshots and whose uuid7 time is more than 24 h old. A commit attempt lasts at most 30 minutes, so none can still record them. The same sweep deletes the files of a removed version whose delete failed. A sweep lists each dataset once and deletes at most 5,000 files of each, and the next commit carries on with the rest. It lists files rather than prefixes because a removed version's prefix keeps the files newer versions share, for as long as those versions stay. A sweep that fails is taken again after 30 minutes.
- **A new reference.** A table that starts to reference demand snapshots, such as a published plan, must be added to the function. A test fails until it is.

Inventory snapshots follow the same retention, with a function of their own (§2.5).

### 2.5 Inventory and master data

An **inventory snapshot** is one version of a tenant's stock balances at one grain. It has every guarantee of a demand snapshot (§2.4), with `snapshot_date` as the period. Its lines, tables (`ingestion.inventory_snapshots`, `ingestion.inventory_snapshot_files`) and files are its own, so it never mixes with demand history of the same grain.

Its retention is that of demand snapshots too (§2.4), after each commit of an inventory batch. The rule is its own function, `ingestion.remove_inventory_snapshots`, with the same safeguards, and a removal is an `inventory_snapshot.removed` audit event. The function keeps the newest 26 versions and every version that a forecast run references (`forecasting.runs.inventory_snapshot_id`, with a foreign key). Work that adds another reference to one, such as a published plan, must store its id in a column with a foreign key and add it to the function. A test fails when such a column or key appears without it, but it cannot see an id kept inside a JSON column.

A batch of items, locations, customers or channels is loaded into the catalog's tables (PostgreSQL) as a `full` load (§2.1):

- **Send the whole list.** The file replaces the dataset. An active code that is not in it becomes inactive. Nothing is deleted, and a later file that has the code makes it active again.
- **History (SCD2).** Every row that a load changes is also written to `catalog.<dataset>_history`, with `valid_from`, the time it was committed, and the `batch_id` that made it. A version lasts until the next one of the same code. The runtime roles never update or delete history. A later step refers to master data by batch and time. The API reads it as of a time.
- **Changes through the API** ([09 §4](09-api-design.md#4-bulk-data-endpoints), [#81](https://github.com/VoryxalSoftworks/project-horizon/issues/81)). An entity added, changed or made inactive through the API writes the same rows and the same history, without a `batch_id`. A change is valid from when it is committed: it cannot be dated in the past or the future. A later file still replaces the dataset: it overwrites the change, and an entity it leaves out becomes inactive.
- **Order and retries.** Loads of a dataset apply one at a time, under a lock, and the one committed last wins. The rows, their history, the batch's state and the audit event are one transaction, so a retried commit applies once.
- **Refused rows.** A batch with a row the catalog refuses, such as `attributes` that are not a JSON object, ends `failed` and changes nothing. Its problem has the rule (`attributes`), how many rows and the first row numbers, never a value. It keeps its row count and staged table.

A batch of **item-locations** (lead time, its standard deviation and review period, [#454](https://github.com/VoryxalSoftworks/project-horizon/issues/454); minimum order quantity and lot multiple, [#46](https://github.com/VoryxalSoftworks/project-horizon/issues/46); the source of an item, [#127](https://github.com/VoryxalSoftworks/project-horizon/issues/127)) is a `full` load too, with the same order and retries. It differs in these points:

- **One table.** `catalog.item_locations` holds the versions themselves: a load adds one for each item-location that changed, and an inactive one for each that its file left out. The last version counts. Nobody updates or deletes a row.
- **One time per load.** All versions of a load have the same `valid_from`, taken under the dataset's lock. A forecast run reads the versions from before it was registered, after waiting for a load in progress. So it sees a whole load or none of it, and a retry sees the same ([inventory §4](06-inventory-optimization.md#4-safety-stock-from-the-forecast-distribution)).
- **Only from files.** The API neither lists nor changes them.
- **The source is not checked here.** `source_location_code` may name a location that the tenant's supply network does not have. The purchase calculation counts such rows ([inventory §6](06-inventory-optimization.md#6-replenishment-suggestions-p2)).

Hierarchies (01-domain-model §5) come as three files, `hierarchy_levels`, `hierarchy_nodes` and `hierarchy_leaves`, and load together:

- **One set.** When a hierarchy batch is validated, the tenant's newest validated batch of each of the three is loaded as one set. Every hierarchy they name gets a new version, checked as a whole tree, and the three batches end `committed`. A tree equal to the latest version keeps that version. An older validated batch that a newer one of its dataset replaced stays `validated`, and nothing loads it.
- **An incomplete set.** Until each of the three has a validated batch, nothing changes. The batch stays `validated` and its `waiting_for` names the ones missing.
- **Order and retries.** Sets load one at a time per tenant, under a lock that is taken before the set is chosen again. The versions, the three batches' state and the audit event are one transaction, so a retried commit applies once.
- **Refused trees.** A set whose tree is invalid, or whose leaves name codes the catalog does not have, changes nothing, and its batches stay `validated`.

### 2.6 Data readiness score

`GET /v1/data-readiness` scores each grain of the tenant's demand history from 0 to 100. The score is the mean of four parts, each from 0 to 1, with these weights:

| Part | Weight | Value |
|---|---|---|
| `history_length` | 30 | Buckets from the first to the last period, over two years (104 weeks, 24 months or 730 days), at most 1 |
| `coverage` | 25 | Active items of master data with at least one recorded period, over all active items |
| `gaps` | 25 | `1 − 5 × missing / periods`, at least 0: a fifth of the periods missing leaves nothing |
| `freshness` | 20 | 1 while the last period is at most 1 bucket old, then down by a third per bucket, to 0 |

- A part that cannot be measured (`coverage` without active items) is `null`, and the others share its weight.
- `periods` and `missing` count every series between its first and last row, as in §2.2.
- The tenant's score is that of the grain committed last. Every grain is listed. Without a profiled snapshot there is no score.
- The numbers are collected after each commit, one snapshot file at a time, holding one line per series, and stored in `ingestion.dq_readiness`. The API reads only those, never the lake. Freshness is measured when the score is read.
- `coverage` is as of the last commit: a change in master data alone does not move it.

## 3. Lake layout

```
s3://horizon-lake-{env}-{region}/
  tenant={tenant_id}/
    uploads/{upload_id}/{file}                                 # files as the tenant sent them, before parsing
    raw/{entity}/ingest_date=YYYY-MM-DD/batch={batch_id}/part-*.parquet
    curated/{entity}/snapshot={snapshot_id}/part-*.parquet
    curated/demand_history/snapshot={snapshot_id}/YYYY-MM-*.parquet   # rows of one month each (§2.4)
    features/{config_id}/snapshot={snapshot_id}/panel.parquet
    outputs/forecast_runs/run={run_id}/
        forecast/part-*.parquet    # one row per series and lag after the as-of date: chosen models, point, quantiles
        output_manifest.json       # every table of the run: parts, rows, SHA-256 (04 §12.1)
        forecast_errors/part-*.parquet  # one row per series: its errors in the backtest, for the ranges of groups (04 §9)
        rolling_errors/part-*.parquet   # the same in units of each series' scale, before the forecast
        backtest/origin=YYYY-MM-DD/model={name}/part-*.parquet   # one row per series and lag (04 §6)
        selection/part-*.parquet   # one row per series: models chosen, classes, rolling error
        selection_weights/part-*.parquet  # one row per series and model averaged: its weight (04 §7)
        calibration/part-*.parquet # one row per model, demand class, lag and quantile: its conformal shift (04 §9)
        backtest_scores/part-*.parquet  # WAPE, bias, MASE per window, model, scope and lag range; holdout coverage and pinball
        profiles/part-*.parquet    # one row per series: keys, demand class, ADI, CV², counts (04 §3)
        corrections/part-*.parquet # one row per corrected period: recorded, corrected, reason (04 §4)
        segments/part-*.parquet    # one row per item-location: ABC, XYZ, default service level (06 §5)
        items_not_sold/part-*.parquet # with an inventory snapshot: items no longer sold, last day sold (04 §4.2)
        item_launches/part-*.parquet # with an inventory snapshot: items launched after the window's first day, launch date (04 §4.2)
        models/                    # serialised global models (LightGBM, NN)
        manifest.json              # code version, config hash, snapshot, timings
    exports/{export_id}/...
  models/{name}/{revision}/{file}   # pretrained models' weights: public files, the same for every tenant (04 §5)
```

- **One prefix per tenant.** `horizon.core.lake` builds every key from a `TenantContext`, so code acting for one tenant cannot name another tenant's objects. `raw/` and `curated/` hold canonical datasets only, and each Parquet file names its contract and version in its schema metadata ([canonical contracts](../03-engineering/canonical-contracts.md)). Parts hold at most 1 million rows each, in row groups of 128 Ki rows, compressed with zstd. A table write ends with `_manifest.json`, listing its parts and their row counts: readers read only what a manifest lists, so they never see a write in progress or a failed one, and a finished table is never rewritten. A retried job rewrites an unfinished one under the same part names. Encoding and decoding run off the event loop, one part ahead of the transfer, so memory stays at about two parts whatever the table's size.
- **Access by runtime** ([security §4.3](08-multi-tenancy-and-security.md#43-database-roles-and-runtime-credentials)): the API writes `uploads/` and reads `exports/`; the worker reads and writes the tenant prefixes, and reads `models/`; nothing else. Only the operator writes `models/`, once per pinned version of a model's weights (`admin publish-weights`); no runtime can. One definition, `infra/lake/policies/`, is read by the local stack (MinIO users), AWS (IAM policies) and OCI (IAM policy statements). Job-scoped credentials for one tenant prefix per job come with the ML job runtime.
- **Bucket:** `horizon-lake-{env}-{region}` (`horizon-lake-local` on the local stack), private, versioned, TLS only, encrypted at rest. On AWS every object under `tenant={tenant_id}/` is encrypted under that tenant's own KMS key, files uploaded by a pre-signed URL included, and a write under another key is refused ([security §6](08-multi-tenancy-and-security.md#6-encryption-and-key-management)). The storage adapter names the key, taken from the object's own prefix, so no caller chooses it. The environment's key encrypts what belongs to no tenant (`models/`, `benchmarks/`). The local stack and the sandbox have no key per tenant at the store ([13 §3](13-hosting-substrates-and-sandbox.md#3-platform-contract)).
- **Object tag `horizon-class`** carries each object's top-level prefix (`uploads`, `raw`, …), and the lifecycle rules (§6) filter on it, because an S3 prefix rule cannot match `tenant=*/raw/` across tenants. OCI's S3 API has no object tags: there the rules match the name pattern `tenant=*/<class>/*` and the runtimes run with `HORIZON_S3_OBJECT_TAGS=false`.
- Curated snapshots are **logical**: a snapshot manifest in PostgreSQL, not a `_manifest.json`, lists the Parquet files that make it up (§2.4), so unchanged partitions are shared between snapshots (copy-on-write at partition level, no data duplication).
- We start with plain Parquet + manifests in PostgreSQL. **Apache Iceberg** is the planned upgrade when we need schema evolution across many tables, time travel by SQL, or external engines (customer data sharing). See [ADR-0005](../02-adr/0005-clickhouse-and-parquet-lake.md).

## 4. Serving store: ClickHouse

ClickHouse holds **projections** for interactive queries; it never decides what is published. PostgreSQL does, and a run becomes visible only after its projection is ready ([forecasting §12.1](04-forecasting-engine.md#121-run-identity-and-publication-contract)). The first local forecast (milestone M0.3) works without ClickHouse; projections arrive in M0.4.

**Implemented** (#18), on one node:
- **Schema.** Versioned migrations in `horizon/core/clickhouse_sql/` (`horizon.core.clickhouse_migrations`; `make migrate` applies them). `schema_migrations` records each file with its SHA-256, and a file changed after it was applied stops the runner.
- **Tables.** `forecast` (per run), `forecast_errors` (per run, one row per series: `sumForEach(errors)` over a group gives its range, [04 §9](04-forecasting-engine.md#9-uncertainty-and-calibration); about 39 MB for 200,000 series), `inventory_policies` (per run, one row per item-location with its levels and every number they came from, [06 §4](06-inventory-optimization.md); #455), `inventory_balances` (per inventory snapshot, the rows of its last day only) with `inventory_balance_snapshots` (the snapshots whose balances are all there; #489), `demand_history` (per snapshot file) and `snapshot_files` (each projected snapshot's files). A month of history is a file shared by every later snapshot that kept it, so it is projected once, not once per snapshot. Keys are the grain's codes, and `series_id` is `cityHash64` of them, computed by ClickHouse, so forecast and history join on it. `qty_cleansed` belongs to a run (its corrections), not to a snapshot, so `demand_history` does not have it. `forecast_series` and `hierarchy_members` serve the planning grid (§4.3); `plan_cell` comes with the edits (#31).
- **Tenant users and profiles** are those of [security §4.2](08-multi-tenancy-and-security.md#42-isolation-layers-per-store) and §4.5 below. The `interactive` profile (readers): `priority` 1, 10 s, 8 threads, 1 GB, 1 M result rows, 20 queries per user. The `batch` profile (loaders): `priority` 10, 600 s, 4 threads, 1 GB, 1 query per user, so one load per tenant. Limits are `CONST` or `MAX`, so a client cannot lift them.
- **Loads.** A demand snapshot is loaded when it is committed (§2.3), and a completed run before it is published, both on the `horizon-projection-load` queue (4 loads per process). A run sends only the files of its snapshot that are not there.
  - The worker sends each Parquet part of the run's `forecast`, `forecast_errors` and `inventory_policies` tables, and each file of its snapshot, as it is (checked against its SHA-256, never decoded), as the tenant's batch user. ClickHouse takes the tenant from the user.
  - Each part is one insert of one block, so it is in ClickHouse whole or not at all.
  - Rows carry their part's or file's SHA-256 (`source`). The tenant's reader counts the rows of each source first, and a part whose rows are all there is not sent again.
  - An insert repeated after a lost answer is dropped by its deduplication token. The table remembers its last 10,000 inserts across tenants, so the token guards a quick retry only; the counts guard the rest. It remembers the token of rows that were deleted too, so the token of a history file holds the day of the load.
  - The tenant's reader then counts each source again against the lake's manifests, and `forecasting.run_projections` records the load. Publication waits for that row. A count that differs fails the load (`projection_mismatch`), and the run stays completed and unpublished. A recorded load is not repeated, except that a re-drive sends the `inventory_policies` of a run that was loaded before they had a projection.
  - An insert may run for the batch profile's 600 s; the activity heartbeats every 30 s meanwhile. No answer from ClickHouse, or an earlier load of the tenant that still runs, is retried for an hour; a memory limit is not.
  - A deployed worker that publishes runs refuses to start without ClickHouse, so a missing variable never publishes a run without its projections. Locally, without ClickHouse settings, runs publish without projections.
  - A load holds about two parts in memory (one sent, the next downloading): with 1M-row parts and 4 loads, size the pod for 8 parts.
- **Replication:** with `HORIZON_CH_CLUSTER` set, the migrations make `Replicated*MergeTree` tables, created `ON CLUSTER` (the server's default replica path and name); without it (the local stack, CI) they stay single-node. A migration's checksum is that of its single-node text, so it is the same on every environment (`horizon.core.clickhouse_migrations`). Users, roles and row policies live in the cluster's replicated access storage. The settings each environment sets: [13 §3.1](13-hosting-substrates-and-sandbox.md#31-clickhouse-settings).
- **Stock balances** (#489). An inventory snapshot's last day is loaded when it is committed, on the same queue and with the same guarantees: only the files that reach that day are read, and ClickHouse keeps their rows of that day. The snapshot is then listed in `inventory_balance_snapshots`, and readers take a listed one only, so never part of a load. A batch replaces every row of its days (§2.4), so the last day is the whole picture. The load of a forecast run also loads the newest inventory snapshot of each grain when it is missing (committed before this projection existed, or its load failed). A failure there is logged and does not hold the run back. Once a snapshot is listed, the worker writes the event `ingestion.balances_loaded` with its id and last day (#553).
- **Retention and re-drive:** §4.4.
- **Not yet:**
  - `CREATE WORKLOAD` shares;
  - the copilot user: metric queries (#135) run as the tenant's reader, in the `interactive` class.

### 4.1 Deployment

- Phase 0 to 2: a 3-node cluster (1 shard × 3 replicas, ClickHouse Keeper), run on EKS with the Altinity operator, on memory-optimised instances with gp3 volumes, in sa-east-1. A managed ClickHouse service is acceptable if it is available in-region at a comparable price; the decision is recorded in [ADR-0005](../02-adr/0005-clickhouse-and-parquet-lake.md).
- Sharding by `tenant_id` is introduced when the cluster exceeds ~5 TB compressed or a single tenant's grid queries need more than one node's cores.
- The node size above is a **starting point, not a sizing decision**. The production size is set from the mixed-load benchmark in §4.5, because shared ClickHouse capacity is the first bottleneck we expect.

### 4.2 Core tables (simplified)

```sql
-- The members of a hierarchy version and their node at each level, for the grid (§4.3).
CREATE TABLE hierarchy_members
(
    tenant_id            UUID,
    hierarchy_version_id UUID,
    member_code          String,          -- an item, location, customer or channel
    nodes                Array(String)    -- its node of level 2, of level 3, … up to the top
)
ENGINE = MergeTree
ORDER BY (tenant_id, hierarchy_version_id, member_code);

-- The point forecast of a run that a plan is built on, one row per series, for the grid (§4.3).
CREATE TABLE forecast_series
(
    tenant_id     UUID,
    run_id        UUID,
    series_id     UInt64,
    item_code     String,                 -- and the location's, customer's and channel's
    first_period  Date,
    forecast      Array(Float64)          -- by period
)
ENGINE = MergeTree
ORDER BY (tenant_id, run_id, series_id);

-- Demand history at bucket grain (already aggregated to the tenant's buckets).
CREATE TABLE demand_history
(
    tenant_id     UUID,
    series_id     UInt64,
    period_start  Date,
    bucket        LowCardinality(String),   -- 'W' | 'M' | 'D'
    qty           Float64,
    qty_cleansed  Float64,                  -- after outlier / stockout correction
    value         Float64,
    snapshot_id   UInt64
)
ENGINE = ReplacingMergeTree(snapshot_id)
PARTITION BY (toYYYYMM(period_start))
ORDER BY (tenant_id, bucket, series_id, period_start);

-- Statistical forecasts: one row per run × series × period, quantiles as a fixed-order array.
CREATE TABLE forecast
(
    tenant_id     UUID,
    run_id        UInt64,
    run_date      Date,                     -- day the run started; drives partitioning only
    series_id     UInt64,
    period_start  Date,
    p50           Float64,
    quantiles     Array(Float64),           -- matches run.quantile_levels
    model         LowCardinality(String)
)
ENGINE = MergeTree
PARTITION BY toYYYYMM(run_date)
ORDER BY (tenant_id, run_id, series_id, period_start);
-- Retention works per run, never per partition: a partition holds many runs,
-- some of which may be pinned. See §4.4.

-- What the edits of a plan version add to its forecast: one row per edit and series (§4.3, ADR-0025).
CREATE TABLE plan_edits
(
    tenant_id       UUID,
    plan_version_id UUID,
    seq             UInt32,               -- the edit's place in planning.adjustments
    series_id       UInt64,
    item_code       String,               -- and the location's, customer's and channel's
    added           Array(Float64)        -- by period of the run, zero outside the edit's own
)
ENGINE = MergeTree
ORDER BY (tenant_id, plan_version_id, seq, series_id);
-- `plan_folds` has the same columns and key: the edits of a plan version up to `seq`, added up, one row per series.
```

Notes:
- The `ORDER BY` key always starts with `tenant_id`. With row policies on top ([security §4](08-multi-tenancy-and-security.md#4-tenant-isolation)), queries prune to one tenant's data immediately.
- The grid's tables have no roll-ups: a query sums one row per series (§4.3).

### 4.3 Grid query pattern

All grid queries are generated by the `planning` module's **query compiler** from a typed request (levels, open rows, filters, periods). No SQL is ever built from user strings: codes and ids travel as parameters.

**One row per series, never one per cell.** On 200,000 series × 52 weeks, a sum over a table with a row per series and period takes about 1.3 s; over one row per series with its periods in an array, about 0.1 s. So the grid's tables hold arrays, and what planners edit keeps that shape ([ADR-0025](../02-adr/0025-keep-plan-edits-per-series.md)).

**Implemented** (`horizon.modules.planning`, #414). What it emits for "region × week, inside one category":

```sql
SELECT node AS code, countIf(first_lag = 1) AS series,
       arraySlice(sumForEach(forecast), {first:UInt32}, {length:UInt32}) AS total
FROM forecast_series_by_code
ANY LEFT JOIN (
    SELECT member_code, nodes[{shown_level:UInt8}] AS node FROM hierarchy_members
    WHERE hierarchy_version_id = {shown_version:UUID}
) AS members ON members.member_code = location_code
WHERE run_id = {run:UUID}
  AND item_code IN (
    SELECT member_code FROM hierarchy_members
    WHERE hierarchy_version_id = {c0_version:UUID} AND nodes[{c0_level:UInt8}] IN {c0:Array(String)}
  )
GROUP BY code ORDER BY code = '', code LIMIT {limit:UInt32}
```

- **Order by code** (#476). `forecast_series_by_code`, `forecast_errors_by_code`, `plan_edits_by_code` and `plan_folds_by_code` are ordered by the codes of the series (item, location, customer, channel, demand type) after the run, or after the plan version and the edit. So a query inside a product node reads the rows of its items, and a page of SKUs is grouped in that order and stops at its last SKU. The edits and errors of a page of SKUs are read for its SKUs only, chosen first in the forecast. Any other level without a product filter still reads a row per series.
  - **Data parts.** A small page of SKUs reads a granule (8,192 rows) or two of every data part of the run. A larger page reads more, and one with a filter that few series pass may read all of it before it has its SKUs. It is fastest once ClickHouse has merged the parts of a load. On 800,000 series the ranges of a page read 24,576 rows in one part and 196,608 in eight. The setting `optimize_aggregation_in_order` is at the end of the query: inside the subquery that chooses the SKUs, ClickHouse ignores it.
  - **Two tables each.** The tables without `_by_code` have the same columns, ordered by a hash of the codes, and hold what was loaded before. `planning.grid_loads.by_code` says which one a run's forecast is in (`RunPeriods.forecast_table`); a run in the old one is read whole, as before, until the next plan made on it has it loaded again by code. Errors, edits and folds are read through `forecast_errors_all`, `plan_edits_all` and `plan_folds_all`, `Merge` tables over both, and an insert first looks there for its rows. A `Merge` table applies the row policies of the tables below it, takes no insert or delete, and does not read in order: a query that has to stop early names the table itself.
  - **A range has to name the item.** `item_code > … AND item_code <= …` reads a part of the table. A range over the five codes as a tuple reads all of it.
  - **Turning it on.** `HORIZON_SERIES_BY_CODE` (on by default) says where new rows go. The version before does not read the new tables, so a cell that already has plans is upgraded in two steps: deploy with it off; then stop the workers of the projection queue, wait until ClickHouse runs no insert of theirs (`system.processes`), turn it on and start them. The stop matters: ClickHouse drops a repeated insert within one table only, so two workers with different values could each write the same edit, and it would count twice. Edits asked for meanwhile wait in the queue. From then on the cell cannot go back to an image that does not read the new tables, and the migration's downgrade refuses while a run is in them.
  - **Why not a projection** of the old tables: on 200,000 series × 52 weeks it read as fast, but took twice the disk, made a delete of one run take 10.7 s instead of 0.2 s (it sorts the whole part again, and parts are shared by tenants), and ran out of the batch user's memory on an insert of 600,000 series that fits without it.
- **Loads.** `PlanGridLoadWorkflow`, on the projection queue, loads the run and the hierarchy versions of a plan version, as the tenant's batch user: the lake's `forecast` parts as they are, turned into arrays by ClickHouse, and the members from PostgreSQL. Each run and each hierarchy version is loaded once, whatever the number of plans on it, counted, and recorded in `planning.grid_loads`, with the demand types of the run's series. A run recorded before #427 has none there and counts as not loaded: loading it again sends nothing and records them.
- **When.** It starts when a plan version is created. A query that finds something missing starts it again and answers `409 grid_not_ready`, which covers a start that failed and a version made before the grid. ClickHouse busy, or without an answer, is tried again for an hour. Any other failure is recorded (`planning.grid_load_failures`), queries answer `409 grid_load_failed`, and the first one after 15 minutes tries once more. Counts that differ (`projection_mismatch`) do not heal: no tenant user may delete, so an operator removes the rows.
- **Retention.** Only the runs of plans are loaded, and those are pinned (§4.4), so nothing deletes these rows yet.
- **Demand types** (#427). A run whose series have several gets one more condition, `demand_type = {demand_type:String}`, in every query of its rows. A request that names none is refused, so two types are never added.
- **Metric queries** (#563) read the same rows for a plan's numbers by up to four dimensions, of several hierarchies at once: one query that joins the members of each hierarchy it groups by, adds the forecast and the edits per row and own period, and only then cuts them into the periods asked for. So the numbers are added and rounded as the grid does it. `forecast_quantity` of a run that a plan is built on is read here too, a row per series ([AI copilot §2.2](07-ai-copilot.md#22-semantic-layer-the-key-safety-and-quality-control)).
- **Ranges.** `grid:ranges` (#418) runs the same query on the run's errors, which have a row per series and the same codes, with `sumForEach(errors)`, at the same time as the query of the numbers. Rows of one series take their own quantiles from `forecast`, by series id. The table is loaded before a run is published, and a plan's run is pinned, so there is nothing more to load.
- **Edits** (#431). A plan with edits takes two queries at the same time, added up by row: the one above, and the same on the edits, which have a row per edit and series with what it adds, up to the last edit that is applied. `PlanEditsWorkflow`, on the same queue, applies them in order. For each, ClickHouse works out the rows as the tenant's reader, and the worker sends them back as the tenant's batch user, a slice at a time. What an edit adds depends only on the edits before it, so a repeat finds the same rows, and their count says whether they are there. One that cannot be applied ends as `failed`, its rows never count, and the next ones follow. An undo (#31) is one more edit, whose rows are those of the edit it takes back with the sign changed.
- **Slices** (#477). An edit, an undo and a fold are worked out and written a slice of the series at a time, so that neither a query nor the worker holds the plan.
  - **What a slice is.** A range of items with about 5 million cells (series × periods) and 400,000 series at most: 3 slices for 200,000 series × 52 weeks, 21 for 2,000,000. An item with over twice that many is cut by `series_id`. The ranges come from the rows of the run and its hierarchies, inside the edit's scope, which never change, so a repeat makes the same slices, and a small edit has one. In the tables ordered by a hash, each slice reads all of the rows: right, but slower.
  - **Whole or absent.** Each slice is one insert of one block. PostgreSQL says when the whole is there: an edit counts once it is `applied`, and a fold once it is in `planning.adjustment_folds`, both after the rows of every slice are counted. What a stop leaves is in no read, and a repeat adds the slices that are missing.
  - **The size is fixed**, like a stored format (`SLICE_CELLS`, `SLICE_SERIES`). Two workers on one edit make the same inserts, and ClickHouse drops the second of each by its deduplication token, also one that ends after the edit was recorded. With two sizes at once it would not, and the edit could count twice. So a release that changes the size stops the workers of the projection queue first, as the setting above does, and so does the release that brings slices.
- **Locks** (#506) are in PostgreSQL only. A query that meets some of them gets, for each level they name, the codes with a number whose bits are the locks that each code passes. `transform` finds that of a series, `bitAnd` puts the levels together, and the result says which locks cover the series, whatever their number. These lists can be longer than the 65,536 characters that ClickHouse takes in the address of a request: the client then sends the parameters in the body, as a form, where each may have 131,072.
- **Folds** (#31). Reads slow down with the rows of edits. So when the rows since the last fold are over 10,000 and over half of the run's series, the worker adds up the edits so far into `plan_folds`, one row per series, and records it in `planning.adjustment_folds`. It does so between edits too, so many that wait together, as those of a copied plan (#433), are not read over each other's rows. A read takes the last fold and the rows of later edits only: at most two and a half rows per series, with the forecast's own. The rows of each edit stay in `plan_edits`, for its history, its undo and the exports of an earlier `seq`. A fold that fails is logged, and the numbers stay right without it. An edit of every series and the fold after it took 4.4 to 6 s on 200,000 series × 52 weeks, and 42 to 52 s on 2,000,000, the largest size measured. No query used over 220 MB of ClickHouse's memory, and the worker's process grew by 105 MB at most. 156 weeks were not measured at 2,000,000 series: by proportion an edit and its fold take about 2.5 minutes. Those times are of #477. With the rules of #107, on a machine 60 to 95 % in use, an edit and its fold took 15 to 26 s at 200,000 and 78 to 109 s at 2,000,000, where an edit without a rule took 11 and 91 s in the same runs, and no query used over 333 MB. The totals that a preview of the whole plan needs took about 3.5 s in ClickHouse at 2,000,000 × 52, one slice after the other.
- **Replay** (#31). The rows of a plan's edits and of its folds are made again from the log (`replay_edits`), whichever are missing, in order: each edit is worked out from the fold before it and the edits since, as the first time. A slice that is there in part is refused. Nothing else may apply edits of that plan meanwhile. No command runs it yet.
- **History by series** (#107). `history_series_by_code` has one row per series of a run that has a record in the last year before the run's first period (52 weeks, 12 months), with its periods in an array, in the order of `forecast_series_by_code`. The edits that are shared by recent sales read it. `demand_history` has a row per series and period, ordered by series, so each slice of an edit would read the whole year of every series.
  - **Loaded with the run,** from the run's own snapshot, in ranges of `series_id` of about 2.5 million cells, each one insert of one block. `planning.grid_loads.history` says that it is there. A plan loaded before #107 gets it with its next edit, or at the first query that needs it, which answers `409 grid_not_ready` meanwhile. When that fails for now, only an edit that needs it waits, with those after it; when it fails for good, that edit ends as `failed`.
  - **Cost.** The load took 17 s for 200,000 series × 52 weeks and 112 s for 2,000,000 on that busy machine, in queries of at most 3.1 s and 208 MB. The rows take 32 and 323 MB on disk, against 48 and 479 MB of the forecast. A year of days (365 periods) was not measured.
  - **The ranges are fixed,** as the slices of an edit are.
- **Comparing a frozen plan with what was sold** (#32, [planning engine §6](05-planning-engine.md#6-forecast-value-added-fva)). The worker reads slices of about 100,000 series, as the tenant's reader, with three queries each: the forecast with the nodes of each series, what was sold from `demand_history`, and the edits by turn. It joins them itself. What a slice has of a node that others share goes to the temporary disk, spread by a hash of the node, and is added up a part at a time. On a development PC that was otherwise idle, a plan with three edits of every series, 13 weeks sold and 17 levels took 8 s at 200,000 series and 108 s at 2,000,000. No query took over 3 s or 190 MB, and the worker's process had 723 MB at most, 208 MB of it before.
- **Months and quarters** are summed from the periods after the query, by the API. A week counts in the month it starts in.
- **A series whose member is in no node** of the hierarchy version gets a row without a code, so the rows of every level add up to the same total.
- **Latency.** `python -m horizon.benchmarks grid` times the routes on 200,000 series on the local stack and names the machine ([development workflow](../03-engineering/development-workflow.md#benchmarks)). CI does not judge the time: a test there fails when a query reads more than a row per series.
- **What support reads** ([#596](https://github.com/VoryxalSoftworks/project-horizon/issues/596), [security §2.3](08-multi-tenancy-and-security.md#23-support-access)). Eleven views (`clickhouse_sql/0016_support.sql`) show the forecast, the history, and the series, edits and folds of plans to a key of `support_keys`. They have no names and no money, and are over single tables, never those of the engine `Merge`. The login has 5 seconds, 2 threads, 500 MB and 10,000 rows a query, and 5 queries at once for all of support, after the tenants' own. An access adds 5,760 hashes for its 4 hours, which go a day later by the table's TTL. A page of a plan takes the numbers and the edits as its export does.

### 4.4 Forecast retention (per run)

ClickHouse partitions group rows by month, and one partition holds many runs of many tenants. **Dropping a partition is therefore never a retention mechanism**: retention deletes run by run, for one tenant at a time.

Row policies do not limit deletes, so no tenant user may delete: the tenant batch users stay insert-only. One identity deletes, `<database>_retention` (role and profile of the same name, `clickhouse_sql/0003_retention.sql`): `ALTER DELETE` on `forecast`, `forecast_errors`, `forecast_series`, `plan_edits` and `plan_folds`, on the `_by_code` tables of the last four, and on `inventory_policies`, `inventory_balances`, `inventory_balance_snapshots`, `demand_history` and `snapshot_files`, nothing else, not even `SELECT`. Only the worker's retention code holds it, and every statement it sends names the tenant, in the tenant's context (`horizon.modules.forecasting.application.retention`, `horizon.core.expired`). `admin clickhouse-identities` creates and rotates it with the tenant users. The erasure of a closed tenant ([ADR-0028](../02-adr/0028-erase-a-closed-tenant.md)) is the one other place that deletes: a job, as the administrator, from every table with a `tenant_id` (`horizon.core.clickhouse_erasure`). It then applies the deletion on the disk (`APPLY DELETED MASK`), since a `DELETE` only marks the rows.

The weekly `ProjectionRetentionWorkflow` (Sunday 04:00 UTC, a `projection-retention` row of `core.due_work` per tenant, started by the scheduler; `admin create-tenant` and `admin projection-retention-enroll` write the row) runs on the projection queue:

1. Reads the tenant's runs from PostgreSQL. A run is **pinned** while it is its scope's published run, and for good once a plan version is built on it (`forecasting.run_pins`, written in the transaction that creates the version, and removed only with the last frozen plan on the run, below). The pass and that transaction take the same lock, so no run is pruned while a plan is being made from it. Every other run that finished at least 7 days ago is pruned. A run being loaded or just published is never touched, and a failed load can be re-driven within those 7 days.
2. Finds the snapshots to delete among those ClickHouse lists, read as the tenant's reader. A snapshot stays while it is the newest of its grain, or the newest that is loaded, which users browse; while a kept run uses it; and for 7 days after its commit. Every other one goes, whether or not a run ever used it, also when ingestion already removed it from PostgreSQL (§6).
3. Deletes the pruned runs' rows of `inventory_policies`, `forecast_errors`, `forecast_errors_by_code` and `forecast`, then the deleted snapshots' `snapshot_files` rows, then the `demand_history` rows of every month file that no kept snapshot has, also those a failed load left. A reader takes a snapshot only while all its files are listed, so it never sees part of one. Lightweight `DELETE … WHERE tenant_id = {t} AND run_id IN (…)`, at most 500 runs, snapshots or files per statement, in the batch workload class (§4.5).
4. Deletes the stock balances of replaced inventory snapshots, their row of `inventory_balance_snapshots` first. Those of a snapshot stay while it is the newest of its grain, or the newest that is loaded, and for 7 days after its commit. No run holds any.
5. Records each pruned run in PostgreSQL (`forecasting.pruned_projections`) and audits the pass (`projection.pruned`, with counts). A repeat deletes nothing; a pass stopped half way deletes what is left the next week. A pruned run is never loaded again and never counts as ready to publish. Loads and the pass take no common lock: rows that a re-drive of a run past its 7 days inserts while the pass deletes that run stay in ClickHouse.

The run's lake outputs stay, so a run's rows can be loaded again from the lake, until the run itself goes (next).

**Old runs and frozen plans** (#463). Two more weekly passes delete for good what is past the retention of §6: `PlanRetentionWorkflow` (Sunday 04:30 UTC, `plan-retention`), then `RunRetentionWorkflow` (05:00, `run-retention`), so that a run goes the same night as the last plan built on it. They run on the projection queue, and only for tenants that have their rows of `core.due_work`: `admin create-tenant` and `admin projection-retention-enroll` write them.

| What goes | Unless |
|---|---|
| A run, 400 days after it ended (one that never ended: after its longest life) | It is published, a plan version of any state is built on it, an export of it has not expired, or a run being computed compares its models with it |
| A **frozen** plan, 2 years after it was frozen on Essencial, 5 on Profissional, or after the years of the contract (`billing.subscriptions.frozen_plan_years`, `admin set-plan --frozen-plan-years`) | No period is known (Enterprise without a recorded one, or no plan), the plan or the period changed in the last 30 days, an export of it has not expired, or a draft or a version in review was made from it |

- A **hold** (`tenancy.retention_holds`, `admin retention-hold`) keeps everything of a tenant that these passes delete, its usage records, and every month of the audit log ([security §10](08-multi-tenancy-and-security.md#10-audit-log)). Plan versions that are not frozen are never deleted, and they keep their runs.
- **The rule is in the database** (`forecasting.runs_past_retention()`, `planning.frozen_plans_past_retention()`), with the periods; no setting changes them. `admin retention-preview` reads the same rule and says what holds each. The worker holds no `DELETE`: it may only execute `forecasting.expire_runs` and `planning.expire_frozen_plans`, which apply the rule on the database's clock. They refuse a caller whose clock is a day away, and let 500 runs and 50 plans of a tenant go in a week.
- **PostgreSQL goes first**, unlike the projection pass, whose rows can be loaded again: a run without its files must not look usable. One transaction deletes the rows, lists them in `forecasting.expired_runs` or `planning.expired_plans`, and audits the pass with counts (`forecast_run.expired`, `plan_version.expired`; also a pass that found nothing). A transaction that publishes, pins, exports or copies one of them at the same time makes the pass wait and leave it, or fails itself.
- **Then ClickHouse and the lake**, from those lists: `forecast`, `forecast_errors`, `forecast_series` and `inventory_policies` and the prefix `outputs/forecast_runs/run={run_id}/` of a run; `plan_edits` and `plan_folds` of a plan; and the `_by_code` tables of both (§4.3). What went is audited too (`forecast_run.purged`, `plan_version.purged`). A row of a list stays open for at least 7 days, the longest life of a workflow's grant, and until a pass finds nothing left. So a pass that stopped is finished by its retry or by the next one, and what a late workflow wrote goes too.
- **What pointed at them:** a version made from a deleted plan loses its `based_on`. A run whose models were compared with a deleted run still names it in its configuration, and audit events keep the id. The number of a deleted version is not used again.

The operator's side, with what can and cannot be undone, is in [Data retention](../04-operations/data-retention.md).

**Re-drive.** `admin projection-redrive --tenant <id> --run <id>` starts the load of one completed run once more, as its own workflow on the projection queue (`ProjectionRedriveWorkflow`, `t-<tenant>:projection-redrive:<run>.<time>`), with a grant the operator command issues under the API's database role; on AWS the command has an identity of its own (08 §4.3). The load is idempotent: what is in ClickHouse is not sent again. It refuses a run that is unknown, not completed or pruned, before anything starts. The request is audited by the operator (`projection.redrive_requested`) and the load by the workflow (`projection.reloaded`). It loads rows only: it does not publish the run.

### 4.5 Workload isolation

The API, workers and ML jobs scale separately, but they all meet in the same ClickHouse cluster. Grid reads, forecast loads, exports, accuracy jobs and other tenants' ingestion compete for the same CPU, memory and disk. Without controls, a large tenant's Monday forecast load can push another tenant's grid past its latency budget. **This contention is the first scaling risk to test.**

**Workload classes.** Every ClickHouse user belongs to exactly one class, enforced by a settings profile on the server, not by the client:

| Class | Who | Profile (starting values, tuned by benchmark) |
|---|---|---|
| `interactive` | Grid and dashboard reads (`t_{tenant}` users) | Highest scheduling priority (`priority` setting); `max_execution_time` 10 s; bounded `max_threads` and `max_memory_usage`; `max_concurrent_queries_for_user` ≈ 20 |
| `assistant` | Copilot semantic-layer queries (`t_{tenant}_copilot`) | Medium priority; `max_execution_time` 20 s; result rows capped |
| `batch` | Forecast loads, plan-cell propagation for large scopes, export reads, accuracy jobs, retention deletes (`loader`, `retention`, `t_{tenant}_batch`) | Lowest priority; `max_threads` ≤ 4 per query; `max_concurrent_queries_for_user` ≈ 2; inserts in blocks of ~1 M rows to limit part counts |

Where the deployed ClickHouse version supports workload scheduling (`CREATE WORKLOAD` / `CREATE RESOURCE`), CPU and disk I/O shares are assigned per class as well, so batch work yields to interactive work under contention instead of only being queued.

**Per-tenant caps in the application**, enforced by Temporal task-queue rate limits and per-tenant semaphores, so one tenant cannot fill the batch class alone:

| Work | Per tenant | Cluster-wide |
|---|---|---|
| Forecast output loads | 1 concurrent | 4 concurrent |
| Export jobs | 2 concurrent | 8 concurrent |
| Ingestion commits | 2 concurrent | 8 concurrent |
| Large-scope propagations | 2 concurrent | 10 concurrent |

**If the benchmark fails** with these controls, escalate in this order: tune profiles → add a replica → route the `batch` class to a dedicated replica, so interactive replicas never execute batch work → shard by tenant.

**Mixed-load benchmark (Phase 1 exit criterion).** Measure grid latency while the cluster is busy, not on an idle cluster:

| Running at the same time | Target |
|---|---|
| A 200 k-series tenant: 40 simulated planners browsing and editing the grid | Grid read p95 < 300 ms; adjustment applied p95 < 3 s for ≤ 50 k leaves |
| A 100 k-series tenant: forecast run completing and loading its output | Run end-to-end < 60 min |
| 10 other tenants (20 k series each): ingestion commits and 2 exports each | No failed jobs; exports complete within 15 min |

The first production cell is sized from the result of this test ([infrastructure §3](11-infrastructure.md#3-production-topology-sa-east-1)), and the test is repeated before each release and whenever the cell is resized ([reliability §6](12-observability-and-reliability.md#6-capacity-management)).

## 5. PostgreSQL

- **Aurora PostgreSQL 16**, Multi-AZ writer + 1 reader in production.
- Schema per module (`catalog.*`, `planning.*`, …) to make ownership visible. One database.
- **Row-level security** on every tenant-scoped table, keyed on `current_setting('app.tenant_id')`, set per transaction by the application ([security §4](08-multi-tenancy-and-security.md#4-tenant-isolation)).
- Migrations with **Alembic**, forward-only in production, with expand → migrate → contract for breaking changes.
- Large tenant tables are **partitioned**: `planning.adjustment` by `tenant_id` hash (16 partitions), `audit.events` by month. The audit months are created by migration, five years ahead, and the first and last are open-ended, so an insert always finds one and no job needs DDL rights. A migration adds the next months, with the vacuum settings of `20261226_2000_audit_address_retention.py`, before the last one starts (November 2031).
- Outbox table (`core.outbox`) for domain events, dispatched by a worker with at-least-once delivery. Consumers are idempotent by event ID. A module writes an event with `horizon.core.outbox.write_event` on the connection of its change; the event id is derived from what it is about, so a repeated step writes it once. The events are `forecasting.run_completed`, `forecasting.run_failed`, `forecasting.schedule_missed`, `tenancy.sso_ending`, `identity.scim_key_ending`, `tenancy.support_requested`, `tenancy.support_opened`, `inventory.urgent_purchases_found`, `ingestion.balances_loaded` and `planning.version_published`. The notifications module consumes all but the last two ([security §9.1](08-multi-tenancy-and-security.md#91-notifications)), the webhooks module those of runs and plans ([security §9.2](08-multi-tenancy-and-security.md#92-webhooks)), and the inventory module the last two ([inventory §6](06-inventory-optimization.md#6-replenishment-suggestions-p2)).
- **Delivery** (`horizon.core.workflows.outbox_dispatch`):
  - **Start.** Writing an event makes its tenant's `outbox-dispatch` row of `core.due_work` due: a trigger on `core.outbox` writes it, so no writer needs a grant on that table. The scheduler then starts the tenant's dispatcher workflow, one at a time per tenant under a fixed workflow id. While events are pending, it looks again every minute.
  - **Delivery.** The dispatcher reads the tenant's pending events oldest first, 100 at a time and at most 2,000 per run. It hands each one to the consumers of its topic (`horizon.core.outbox.Consumer`), in order, then marks it delivered. Delivery is at least once, so every consumer must record what it took with `first_delivery` in the transaction of its effect: a repeated delivery then has one effect. That record lasts as long as the event (7 days after delivery); the same event id written again after that is a new event.
  - **Failures.** A consumer that fails is retried with backoff (1 s doubling, 8 attempts, about 4 minutes), and only that tenant's dispatcher waits. Then:
    - a consumer that refuses the event (a non-retryable error) has it parked at once: kept with the exception's class name, counted, and not delivered again. The next event goes on;
    - any other failure (a dependency down) stops the run with the event in its place, and the next look tries again. An outage therefore holds the tenant's events in order rather than parking them one after another. After 12 failed runs, about an hour, the event is parked and the next one goes on.
    - Parked events, and the consumer records of parked and pending events, are kept.
  - **Re-drive.** Once the cause is fixed, `admin outbox-redrive --tenant <id> [--topic <topic>]` makes the tenant's parked events pending again, with their retries starting over, and its dispatcher due. They keep their creation time, so they go before newer pending events. A consumer that took an event before it was parked makes no second effect. Each topic re-driven is audited (`outbox.redriven`: topic and count, never a payload); a re-drive that finds nothing parked is not. `admin outbox-parked --tenant <id> [...] [--tenants-file F]` prints how many events of each tenant are parked. The operator names the tenants, since no role can list events across them.
  - **Writers.** Each event moves its tenant's due row, so concurrent writers of one tenant queue on that row until they commit: write an event late in the transaction of its change.
  - **Order.** The order is creation order per tenant. A run starts no delivery after 18 minutes and one delivery, its retries included, takes at most 6, so a run ends within its 30-minute budget and two runs of one tenant do not overlap. Two transactions of one tenant that commit out of their start order can be delivered out of order, so a consumer must not depend on order across unrelated changes.
  - **Events from before the dispatcher.** Events written before the migration that added it have no due row: the migration cannot list them across tenants under forced RLS. The tenant's next event makes the row due, and the dispatcher then delivers those too.
  - **Retention.** Delivered events, and consumers' records, are deleted 7 days after delivery, 1,000 rows per statement, at the end of a dispatcher run.

## 6. Data lifecycle and retention

| Data | Default retention | Notes |
|---|---|---|
| Raw batches | 13 months | Then moved to S3 Glacier Instant Retrieval (OCI Infrequent Access); deleted after 3 years unless the contract says otherwise |
| Uploads | 30 days | Parsed into raw batches; the file is kept only for re-parsing and support |
| Exports | 7 days | The download link expires sooner ([§7](#7-data-exports-and-sharing)) |
| Old object versions, unfinished multipart uploads | 7 days | Versioning protects against a bad overwrite or delete, not as a backup |
| Curated snapshots | Last 26 snapshots per tenant and grain + every snapshot referenced by a forecast run or a published plan | Enforced after each commit, for demand (§2.4) and inventory (§2.5) snapshots; plans reference none themselves: the run a plan is built on holds its own |
| Forecast runs | 400 days after they ended; a run a plan version is built on is **pinned** until the last such plan is deleted | Needed for accuracy at lag and audit. Deleted run by run, never by partition, from every store ([§4.4](#44-forecast-retention-per-run)) |
| Frozen plans | 2 years on Essencial, 5 on Profissional, or what the contract says (at least 2); without a known period they stay | Key evidence for FVA and accuracy. Deleted with the pins only they hold ([§4.4](#44-forecast-retention-per-run)). Versions in another state are not deleted |
| Audit log | 5 years after the end of the month; the IP address and the browser, 6 months after the event | Append-only, but for the two columns that `audit.clear_addresses` empties, tenant by tenant, unless the tenant is on hold; whole months are dropped, for all tenants at once ([security §10](08-multi-tenancy-and-security.md#10-audit-log)). A hold of any tenant keeps every month. Each day's digest is locked in the audit bucket as long as its month is kept, and deleted after 6 years |
| Usage records and warnings | 5 years after the end of the month | `billing.expire_usage`, from the daily usage job, by whole months: a month's peak comes from its days. A hold keeps the tenant's own |
| Invoices | 5 years after the end of the month they were due in | The same function and hold; their lines go with them. The claim for the payment runs from the due date, so an invoice stays a month or two longer than the usage it was made from |
| Tenant deletion | Data removed within 30 days of contract end, certificate of deletion issued | The tenant is closed first, and its data waits at least 14 days ([ADR-0026](../02-adr/0026-close-a-tenant-before-erasing-it.md)); it is then erased in every store, and certified at least 7 days later ([ADR-0028](../02-adr/0028-erase-a-closed-tenant.md)). Backups age out within 35 days |

### Every table and prefix

`horizon.core.retention` declares how long each table and bucket prefix keeps its rows or files, its data class, and what deletes them. A test compares it with the databases' catalogs, the lake's layout, the bucket policies and this table, and checks that what is named does the deleting. A new table fails it until it is declared.

- **`erasure of the tenant (#462)`** means that nothing deletes these rows before the tenant is erased ([ADR-0028](../02-adr/0028-erase-a-closed-tenant.md)). It says what happens; nobody chose it as a period. What an erasure leaves, and why, is in [security §8](08-multi-tenancy-and-security.md#8-lgpd-and-privacy).
- **`nothing: no tenant's data`** marks what belongs to the platform.
- Plans that are not frozen are among them too: their function deletes frozen ones only (§4.4).

<!-- retention -->
| Where | Data class | Kept | Deleted by |
|---|---|---|---|
| PostgreSQL: `audit.dropped_months`, `audit.month_holds`, `public.alembic_version`, `tenancy.support_logins` | technical | Always | nothing: no tenant's data |
| PostgreSQL: `audit.events` | evidence | 5 years after its month; address and browser, 6 months after the event | database function `audit.drop_expired_month` |
| PostgreSQL: `billing.invoice_lines` | evidence | With its invoice | foreign key `billing.invoices` |
| PostgreSQL: `billing.invoices` | evidence | 5 years after the month it was due in | database function `billing.expire_usage` |
| PostgreSQL: `billing.plan_changes`, `forecasting.expired_runs`, `identity.api_keys`, `ingestion.agents`, `planning.expired_plans`, `suppliers.copies`, `suppliers.copy_openings`, `tenancy.support_accesses` | evidence | Until the tenant is erased | erasure of the tenant (#462) |
| PostgreSQL: `billing.subscriptions`, `billing.terms`, `forecasting.published_runs`, `forecasting.run_schedules`, `ingestion.agent_plans`, `ingestion.column_mappings`, `ingestion.dq_settings`, `ingestion.source_mapping_versions`, `ingestion.source_mappings`, `inventory.policies`, `inventory.replenishment_automation`, `inventory.segmentation_settings`, `inventory.supply_network_locations`, `inventory.supply_networks`, `tenancy.feature_flags`, `tenancy.platform_flags`, `tenancy.retention_holds`, `tenancy.scim_groups`, `tenancy.sso_connections`, `tenancy.sso_domains`, `webhooks.endpoints` | configuration | While it is set, or until the tenant is erased | erasure of the tenant (#462) |
| PostgreSQL: `billing.usage_daily`, `billing.usage_warnings` | evidence | 5 years after its month | database function `billing.expire_usage` |
| PostgreSQL: `catalog.channels`, `catalog.channels_history`, `catalog.customers`, `catalog.customers_history`, `catalog.hierarchies`, `catalog.hierarchy_leaves`, `catalog.hierarchy_levels`, `catalog.hierarchy_nodes`, `catalog.hierarchy_versions`, `catalog.item_locations`, `catalog.items`, `catalog.items_history`, `catalog.locations`, `catalog.locations_history`, `forecasting.events`, `ingestion.batches`, `ingestion.uploads`, `inventory.policy_simulations`, `inventory.purchase_releases`, `inventory.recommendations`, `inventory.replenishment_calculations`, `sop.cycles`, `suppliers.share_items`, `suppliers.shares`, `suppliers.suppliers` | business | Until the tenant is erased | erasure of the tenant (#462) |
| PostgreSQL: `core.consumed_events`, `core.outbox` | technical | 7 days after delivery | scheduled workflow `outbox-dispatch` |
| PostgreSQL: `core.due_work` | technical | While the work is due again | foreign key `tenancy.tenants` |
| PostgreSQL: `forecasting.exports` | derived | With its run or its plan | database function `forecasting.expire_runs` |
| PostgreSQL: `forecasting.pruned_projections`, `forecasting.run_accuracy`, `forecasting.run_projections`, `forecasting.runs` | derived | With its run: 400 days | database function `forecasting.expire_runs` |
| PostgreSQL: `forecasting.run_pins`, `planning.adjustment_folds`, `planning.adjustments`, `planning.grid_load_failures`, `planning.plan_version_hierarchies`, `planning.plan_versions` | business | Frozen: 2 or 5 years, or the contract's | database function `planning.expire_frozen_plans` |
| PostgreSQL: `forecasting.run_starts`, `ingestion.retention_sweeps`, `ingestion.source_mapping_runs`, `tenancy.clickhouse_users` | technical | Until the tenant is erased | erasure of the tenant (#462) |
| PostgreSQL: `identity.user_preferences`, `notifications.preferences`, `tenancy.members` | personal | Until the user is deleted or the tenant is erased | erasure of the tenant (#462) |
| PostgreSQL: `ingestion.demand_snapshot_files`, `ingestion.demand_snapshots`, `ingestion.dq_readiness` | business | The last 26 versions, and those in use | database function `ingestion.remove_demand_snapshots` |
| PostgreSQL: `ingestion.dq_batch_profiles`, `ingestion.dq_reports`, `ingestion.dq_series` | derived | Until the tenant is erased | erasure of the tenant (#462) |
| PostgreSQL: `ingestion.inventory_snapshot_files`, `ingestion.inventory_snapshots` | business | The last 26 versions, and those in use | database function `ingestion.remove_inventory_snapshots` |
| PostgreSQL: `notifications.deliveries` | personal | With its notice | foreign key `notifications.notices` |
| PostgreSQL: `notifications.notices` | personal | 90 days | scheduled workflow `notification-mail` |
| PostgreSQL: `planning.comment_mentions` | personal | With its comment | foreign key `planning.comments` |
| PostgreSQL: `planning.comments`, `planning.demand_reviews` | business | With its plan version | foreign key `planning.plan_versions` |
| PostgreSQL: `planning.demand_review_owners` | business | With its demand review | foreign key `planning.demand_reviews` |
| PostgreSQL: `planning.demand_review_sign_offs` | business | With its owner's row | foreign key `planning.demand_review_owners` |
| PostgreSQL: `planning.fva_results` | derived | With its plan's comparison | foreign key `planning.plan_accuracy` |
| PostgreSQL: `planning.grid_loads` | technical | A run's: with it. A hierarchy's: until the tenant is erased | database function `forecasting.expire_runs` |
| PostgreSQL: `planning.plan_accuracy` | derived | With its plan version | foreign key `planning.plan_versions` |
| PostgreSQL: `platform.grant_runs` | technical | Until the grant expires | scheduled workflow `grant-runs-purge` |
| PostgreSQL: `platform.idempotency_keys` | technical | 24 hours | scheduled workflow `idempotency-purge` |
| PostgreSQL: `sop.stage_moves`, `sop.stage_owners`, `sop.tasks` | business | With its cycle | foreign key `sop.stages` |
| PostgreSQL: `sop.stages` | business | With its cycle | foreign key `sop.cycles` |
| PostgreSQL: `suppliers.copy_lines` | business | 90 days after the copy was replaced or withdrawn | scheduled workflow `supplier-copies` |
| PostgreSQL: `suppliers.directory` | personal | While the person has access, or until the tenant is erased | erasure of the tenant (#462) |
| PostgreSQL: `suppliers.people`, `tenancy.member_changes`, `tenancy.scim_users` | personal | Until the tenant is erased | erasure of the tenant (#462) |
| PostgreSQL: `tenancy.closings`, `tenancy.erasures` | evidence | 5 years after the certificate of the tenant's erasure | database function `tenancy.expire_erased` |
| PostgreSQL: `tenancy.scim_group_changes` | technical | Until the change is made | process `horizon.entrypoints.worker` |
| PostgreSQL: `tenancy.scim_group_members` | personal | While the user is in the group, or until the tenant is erased | erasure of the tenant (#462) |
| PostgreSQL: `tenancy.support_seeds` | technical | Until the access ends, 4 hours at most | database trigger `tenancy.support_access_seed` |
| PostgreSQL: `tenancy.tenant_requests` | evidence | 90 days after it ended | process `horizon.entrypoints.provisioner` |
| PostgreSQL: `tenancy.tenants` | configuration | 5 years after the certificate of the tenant's erasure | database function `tenancy.expire_erased` |
| PostgreSQL: `webhooks.deliveries` | technical | 90 days | scheduled workflow `webhook-delivery` |
| ClickHouse: `demand_history`, `forecast`, `forecast_errors`, `forecast_errors_by_code`, `inventory_balance_snapshots`, `inventory_balances`, `inventory_policies`, `snapshot_files` | derived | 7 days after nothing uses it | scheduled workflow `projection-retention` |
| ClickHouse: `forecast_errors_all` | derived | As `forecast_errors` and its table by code | no rows of its own: reads `forecast_errors` |
| ClickHouse: `forecast_series`, `forecast_series_by_code`, `history_series_by_code` | derived | With its run: 400 days | scheduled workflow `run-retention` |
| ClickHouse: `hierarchy_members` | derived | Until the tenant is erased | erasure of the tenant (#462) |
| ClickHouse: `plan_edits`, `plan_edits_by_code`, `plan_folds`, `plan_folds_by_code` | business | Frozen: 2 or 5 years, or the contract's | scheduled workflow `plan-retention` |
| ClickHouse: `plan_edits_all` | derived | As `plan_edits` and its table by code | no rows of its own: reads `plan_edits` |
| ClickHouse: `plan_folds_all` | derived | As `plan_folds` and its table by code | no rows of its own: reads `plan_folds` |
| ClickHouse: `schema_migrations` | technical | Always | nothing: no tenant's data |
| ClickHouse: `support_keys` | technical | A day after the key's time | the table's TTL, by the column `valid_until` |
| Buckets: `audit/` | evidence | 6 years | bucket lifecycle `audit_digests` |
| Buckets: `benchmarks/public/`, `models/` | technical | Always | nothing: no tenant's data |
| Buckets: `tenant=*/curated/` | business | The last 26 versions, and those in use | database function `ingestion.remove_demand_snapshots` |
| Buckets: `tenant=*/exports/` | derived | 7 days | bucket lifecycle `exports` |
| Buckets: `tenant=*/features/` | derived | Nothing writes there yet | erasure of the tenant (#462) |
| Buckets: `tenant=*/outputs/forecast_runs/` | derived | With its run: 400 days | scheduled workflow `run-retention` |
| Buckets: `tenant=*/raw/` | business | 3 years | bucket lifecycle `raw` |
| Buckets: `tenant=*/uploads/` | business | 30 days | bucket lifecycle `uploads` |
<!-- /retention -->

## 7. Data exports and sharing

- Self-service exports (CSV, XLSX, Parquet) of any grid view or entity, produced as async jobs into `exports/` and downloaded through an API endpoint that checks the tenant and permission, then redirects to a pre-signed URL valid for 60 seconds ([security §4.2](08-multi-tenancy-and-security.md#42-isolation-layers-per-store)).
  - **Implemented** for forecast runs ([API design §4](09-api-design.md#4-bulk-data-endpoints)): `forecasting.exports` records each export under forced RLS (the API inserts and reads, the worker updates). A workflow on the `horizon-forecast-export` queue writes the file to `exports/{export_id}/` from the run's stored tables and the snapshot it names, so an export never changes. Workers of that queue run two exports per process; the per-tenant caps of [§4.5](#45-workload-isolation) are not enforced yet. The worker makes the file in blocks of 2,000 series and never holds the run (#478). The run's tables are in the order of its series and are read part by part. The snapshot's files are in no such order, so the history first goes through a compressed temporary file, cut by ranges of series. Every block is checked against its snapshot, and one that does not line up fails the export (`run_inputs_changed`) before the file is sent. The file is written to the worker's temporary disk, then sent to the lake: an export worker needs ephemeral disk for its largest exports, two at once. For 200,000 series, 3 years of weeks and 52 of forecast, that is 4.2 GB of CSV and 0.6 GB for the history, about 19 bytes per row. As Parquet that export took 70 s and 0.8 GB of memory above an idle process, and one of 40,000 series 0.6 GB (2026-12-25, a busy PC). The memory is that of one lake file of at most 1 million rows and of one block, whatever the number of series; a block grows with its periods. The time grows with the rows, and an attempt has 30 minutes. CSV, XLSX and Parquet (#36): a Parquet file has typed columns and one zstd row group per block. An XLSX that would not fit in one worksheet fails before the history is read; CSV and Parquet have no row limit. The API's credentials can read `exports/` only, and it signs the 60-second link.
  - **Implemented** for plan versions (#314), through the same table, workflow, queue and file writers. The export records the plan version and the `seq` of its last edit when it is asked for, so later edits do not change the file. Its rows come from ClickHouse, as the tenant's reader: the tables of the grid ([§4.3](#43-grid-query-pattern)), so a file and the grid agree. The worker reads up to 500,000 rows at a time while it writes them, so neither it nor a query holds the plan. A block takes the edits up to the last fold at or before that `seq` from the fold, and only the later ones from their own rows (#478). On 200,000 series × 52 weeks with 5 edits of every series, folded, and 333 small ones, an export took 44 s instead of 85 s, on a busy PC. A fold whose rows are not all there is not used. An export that finds other than the number of series that the run was loaded with fails (`projection_mismatch`). The workers of the queue need ClickHouse for these exports.
- **Scheduled exports** to a customer bucket (S3, Azure Blob, GCS, SFTP) for BI integration.
- Phase 3: read-only **data share** (Iceberg tables with per-tenant credentials) for customers with a data lake.
